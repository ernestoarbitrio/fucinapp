import datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError
import base64
import os
import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings

from anagrafica.models import Quota
from anagrafica.tests import LUIGI, make_socio
from reports.models import Newsletter, NewsletterAllegato, Verbale


def _make_quota(socio, anno, mese):
    Quota.objects.filter(socio=socio, anno=anno).delete()
    return Quota.objects.create(
        socio=socio,
        anno=anno,
        importo=Decimal("10.00"),
        stato="pagata",
        data_inizio=datetime.date(anno, mese, 1),
        data_scadenza=datetime.date(anno, 12, 31),
        data_pagamento=datetime.date(anno, mese, 1),
    )


class VerbaleModelTests(TestCase):
    def test_auto_assigns_numero_progressivo(self):
        v = Verbale(data=datetime.date(2026, 3, 15))
        v.save()
        self.assertEqual(v.numero_progressivo, 1)

    def test_increments_within_same_year(self):
        Verbale.objects.create(data=datetime.date(2026, 1, 10))
        v2 = Verbale.objects.create(data=datetime.date(2026, 6, 20))
        self.assertEqual(v2.numero_progressivo, 2)

    def test_resets_for_new_year(self):
        Verbale.objects.create(data=datetime.date(2025, 5, 1))
        v = Verbale.objects.create(data=datetime.date(2026, 1, 1))
        self.assertEqual(v.numero_progressivo, 1)

    def test_unique_constraint_per_year(self):
        Verbale.objects.create(data=datetime.date(2026, 1, 1))
        with self.assertRaises(IntegrityError):
            Verbale(data=datetime.date(2026, 6, 1), numero_progressivo=1).save()

    def test_same_numero_different_years_allowed(self):
        v1 = Verbale.objects.create(data=datetime.date(2025, 1, 1))
        v2 = Verbale.objects.create(data=datetime.date(2026, 1, 1))
        self.assertEqual(v1.numero_progressivo, 1)
        self.assertEqual(v2.numero_progressivo, 1)

    def test_str(self):
        v = Verbale.objects.create(data=datetime.date(2026, 4, 14))
        self.assertEqual(str(v), "Verbale n.1/2026 del 14/04/2026")

    def test_ordering(self):
        v1 = Verbale.objects.create(data=datetime.date(2026, 1, 1))
        v2 = Verbale.objects.create(data=datetime.date(2026, 6, 1))
        self.assertEqual(list(Verbale.objects.all()), [v2, v1])

    def test_popola_consiglio_direttivo(self):
        from configurazione.models import ConfigurazioneAnnuale

        s1 = make_socio()
        s2 = make_socio(**LUIGI)
        ca = ConfigurazioneAnnuale.get(2026)
        ca.consiglio_direttivo.set([s1, s2])

        v = Verbale.objects.create(data=datetime.date(2026, 1, 1))
        for name in ["Mario Rossi", "Luigi Bianchi"]:
            self.assertIn(name, v.consiglio_direttivo)


class AssegnaSociTests(TestCase):
    def setUp(self):
        self.s1 = make_socio()
        self.s2 = make_socio(**LUIGI)
        Quota.objects.all().delete()

    def test_assigns_soci_with_data_inizio_before_date(self):
        _make_quota(self.s1, 2026, 1)  # data_inizio Jan
        _make_quota(self.s2, 2026, 5)  # data_inizio May
        v = Verbale.objects.create(data=datetime.date(2026, 4, 30))
        v.assegna_soci()
        self.assertIn(self.s1, v.soci.all())  # Jan <= Apr
        self.assertNotIn(self.s2, v.soci.all())  # May > Apr

    def test_includes_data_inizio_on_same_day(self):
        _make_quota(self.s1, 2026, 4)  # data_inizio Apr 1
        v = Verbale.objects.create(data=datetime.date(2026, 4, 1))
        v.assegna_soci()
        self.assertIn(self.s1, v.soci.all())

    def test_excludes_socio_already_in_another_verbale(self):
        _make_quota(self.s1, 2026, 1)
        v1 = Verbale.objects.create(data=datetime.date(2026, 1, 31))
        v1.assegna_soci()
        self.assertIn(self.s1, v1.soci.all())

        _make_quota(self.s2, 2026, 2)
        v2 = Verbale.objects.create(data=datetime.date(2026, 2, 28))
        v2.assegna_soci()
        self.assertNotIn(self.s1, v2.soci.all())  # already in v1
        self.assertIn(self.s2, v2.soci.all())

    def test_socio_can_appear_in_different_years(self):
        _make_quota(self.s1, 2025, 1)
        _make_quota(self.s1, 2026, 1)
        v1 = Verbale.objects.create(data=datetime.date(2025, 1, 31))
        v1.assegna_soci()
        v2 = Verbale.objects.create(data=datetime.date(2026, 1, 31))
        v2.assegna_soci()
        self.assertIn(self.s1, v1.soci.all())
        self.assertIn(self.s1, v2.soci.all())

    def test_clean_rejects_when_no_eligible_soci(self):
        from django.core.exceptions import ValidationError

        v = Verbale(data=datetime.date(2026, 4, 30))
        with self.assertRaises(ValidationError):
            v.clean()


class GeneraVerbaleMensileTests(TestCase):
    def setUp(self):
        self.s1 = make_socio()
        Quota.objects.all().delete()

    def test_creates_verbale_when_soci_available(self):
        _make_quota(self.s1, 2026, 1)
        out = StringIO()
        call_command("genera_verbale_mensile", stdout=out)
        self.assertEqual(Verbale.objects.count(), 1)
        self.assertIn("1 soci", out.getvalue())

    def test_skips_when_no_soci(self):
        out = StringIO()
        call_command("genera_verbale_mensile", stdout=out)
        self.assertEqual(Verbale.objects.count(), 0)
        self.assertIn("Nessun socio", out.getvalue())


class NewsletterModelTests(TestCase):
    def test_str(self):
        nl = Newsletter.objects.create(oggetto="Test", corpo="<p>Hi</p>")
        self.assertIn("Test", str(nl))
        self.assertIn("Bozza", str(nl))

    def test_default_stato_is_bozza(self):
        nl = Newsletter.objects.create(oggetto="Test", corpo="<p>Hi</p>")
        self.assertEqual(nl.stato, "bozza")

    def test_get_destinatari_tutti(self):
        s1 = make_socio(consenso_marketing=True)
        make_socio(**LUIGI, consenso_marketing=False)
        nl = Newsletter(destinatari="tutti")
        qs = nl.get_destinatari_queryset()
        self.assertIn(s1, qs)
        self.assertEqual(qs.count(), 1)

    def test_get_destinatari_in_regola(self):
        s1 = make_socio(consenso_marketing=True)
        _make_quota(s1, 2026, 1)
        s2 = make_socio(**LUIGI, consenso_marketing=True)
        Quota.objects.filter(socio=s2).delete()
        nl = Newsletter(destinatari="in_regola")
        qs = nl.get_destinatari_queryset()
        self.assertIn(s1, qs)
        self.assertNotIn(s2, qs)

    def test_get_destinatari_scaduti(self):
        s1 = make_socio(consenso_marketing=True)
        Quota.objects.filter(socio=s1).delete()
        _make_quota(s1, 2024, 1)  # old expired quota
        s2 = make_socio(**LUIGI, consenso_marketing=True)
        _make_quota(s2, 2026, 1)  # active quota
        nl = Newsletter(destinatari="scaduti")
        qs = nl.get_destinatari_queryset()
        self.assertIn(s1, qs)
        self.assertNotIn(s2, qs)

    def test_excludes_non_approvati(self):
        make_socio(consenso_marketing=True, approvato=False)
        nl = Newsletter(destinatari="tutti")
        self.assertEqual(nl.get_destinatari_queryset().count(), 0)

    @patch("resend.Emails.send")
    def test_invia_sends_and_updates_stato(self, mock_send):
        make_socio(consenso_marketing=True)
        nl = Newsletter.objects.create(
            oggetto="Test", corpo="<p>Ciao</p>", destinatari="tutti"
        )
        sent = nl.invia()
        self.assertEqual(sent, 1)
        nl.refresh_from_db()
        self.assertEqual(nl.stato, "inviata")
        self.assertEqual(nl.num_destinatari, 1)
        self.assertIsNotNone(nl.data_invio)
        mock_send.assert_called_once()

    @patch("resend.Emails.send")
    def test_invia_returns_zero_when_no_recipients(self, mock_send):
        nl = Newsletter.objects.create(
            oggetto="Test", corpo="<p>Ciao</p>", destinatari="tutti"
        )
        sent = nl.invia()
        self.assertEqual(sent, 0)
        mock_send.assert_not_called()


class NewsletterAdminTests(TestCase):
    def setUp(self):
        self.client = Client()
        User.objects.create_superuser("admin", "admin@example.com", "password")
        self.client.login(username="admin", password="password")

    def test_add_page_loads(self):
        response = self.client.get("/admin/reports/newsletter/add/")
        self.assertEqual(response.status_code, 200)

    def test_preview_page(self):
        nl = Newsletter.objects.create(oggetto="Test", corpo="<p>Hi</p>")
        response = self.client.get(f"/admin/reports/newsletter/{nl.pk}/preview/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test")

    def test_sent_newsletter_cannot_be_edited(self):
        nl = Newsletter.objects.create(
            oggetto="Test", corpo="<p>Hi</p>", stato="inviata"
        )
        response = self.client.post(
            f"/admin/reports/newsletter/{nl.pk}/change/",
            {"oggetto": "Changed", "corpo": "<p>X</p>", "destinatari": "tutti"},
        )
        nl.refresh_from_db()
        assert response.status_code == 403
        self.assertEqual(nl.oggetto, "Test")  # unchanged


class NewsletterAllegatiTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, self.media, True)
        self.client = Client()
        User.objects.create_superuser("admin", "admin@example.com", "password")
        self.client.login(username="admin", password="password")
        self.nl = Newsletter.objects.create(oggetto="T", corpo="<p>x</p>")

    def _allegato(self, name="a.pdf", content=b"data"):
        return NewsletterAllegato.objects.create(
            newsletter=self.nl, file=SimpleUploadedFile(name, content)
        )

    def _post(self, files, nl=None):
        nl = nl or self.nl
        data = {
            "oggetto": nl.oggetto,
            "corpo": nl.corpo,
            "destinatari": "tutti",
            "allegati-TOTAL_FORMS": str(len(files)),
            "allegati-INITIAL_FORMS": "0",
            "allegati-MIN_NUM_FORMS": "0",
            "allegati-MAX_NUM_FORMS": "1000",
        }
        for i, f in enumerate(files):
            data[f"allegati-{i}-file"] = f
        return self.client.post(f"/admin/reports/newsletter/{nl.pk}/change/", data)

    def test_nome_originale_and_path(self):
        a = self._allegato("programma.pdf")
        self.assertEqual(a.nome_originale, "programma.pdf")
        self.assertIn(f"newsletter_allegati/{self.nl.pk}/", a.file.name)

    def test_inline_upload_ok(self):
        r = self._post(
            [SimpleUploadedFile("a.pdf", b"x"), SimpleUploadedFile("b.png", b"y")]
        )
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.nl.allegati.count(), 2)

    def test_rejects_more_than_five(self):
        files = [SimpleUploadedFile(f"{i}.pdf", b"x") for i in range(6)]
        r = self._post(files)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.nl.allegati.count(), 0)

    def test_rejects_file_over_5mb(self):
        r = self._post([SimpleUploadedFile("big.pdf", b"x" * (5 * 1024 * 1024 + 1))])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.nl.allegati.count(), 0)

    def test_rejects_total_over_10mb(self):
        size = 4 * 1024 * 1024
        files = [SimpleUploadedFile(f"{i}.pdf", b"x" * size) for i in range(3)]
        r = self._post(files)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.nl.allegati.count(), 0)

    def test_rejects_bad_extension(self):
        r = self._post([SimpleUploadedFile("virus.exe", b"x")])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.nl.allegati.count(), 0)

    @patch("resend.Emails.send")
    def test_invia_includes_attachments_every_batch(self, mock_send):
        self._allegato("a.pdf", b"hello")
        make_socio(consenso_marketing=True)
        self.nl.invia()
        payload = mock_send.call_args[0][0]
        self.assertEqual(
            payload["attachments"],
            [{"filename": "a.pdf", "content": base64.b64encode(b"hello").decode()}],
        )

    @patch("resend.Emails.send")
    def test_invia_aborts_when_file_missing(self, mock_send):
        a = self._allegato()
        make_socio(consenso_marketing=True)
        os.remove(a.file.path)
        self.assertEqual(self.nl.invia(), 0)
        mock_send.assert_not_called()
        self.nl.refresh_from_db()
        self.assertEqual(self.nl.stato, "bozza")
        self.assertIn("Allegato", self.nl.ultimo_errore)

    @patch("resend.Emails.send")
    def test_send_test_includes_attachments(self, mock_send):
        self._allegato("a.pdf", b"hello")
        self.client.get(f"/admin/reports/newsletter/{self.nl.pk}/send-test/")
        payload = mock_send.call_args[0][0]
        self.assertEqual(payload["attachments"][0]["filename"], "a.pdf")

    def test_file_removed_on_allegato_delete(self):
        a = self._allegato()
        path = a.file.path
        self.assertTrue(os.path.exists(path))
        a.delete()
        self.assertFalse(os.path.exists(path))

    def test_files_removed_on_newsletter_delete(self):
        a = self._allegato()
        path = a.file.path
        self.nl.delete()
        self.assertFalse(os.path.exists(path))

    def test_preview_lists_allegati(self):
        self._allegato("programma.pdf")
        r = self.client.get(f"/admin/reports/newsletter/{self.nl.pk}/preview/")
        self.assertContains(r, "programma.pdf")

    def test_sent_newsletter_allegati_not_editable(self):
        a = self._allegato()
        Newsletter.objects.filter(pk=self.nl.pk).update(stato="inviata")
        r = self.client.post(
            f"/admin/reports/newsletter/{self.nl.pk}/change/",
            {
                "allegati-TOTAL_FORMS": "1",
                "allegati-INITIAL_FORMS": "1",
                "allegati-0-id": a.pk,
                "allegati-0-newsletter": self.nl.pk,
                "allegati-0-DELETE": "on",
            },
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.nl.allegati.count(), 1)
