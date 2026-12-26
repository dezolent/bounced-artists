from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from artists.models import Artist, ArtistMembership, ArtistResourceGrant, Organization
from catalog.models import Recording, Release
from portal.fanlink_sites import DiscoveryError, MAX_BYTES, parse_paths, website_paths
from portal.models import EditorialChange
from publishing.models import FanlinkPage, Website


ORIGIN = "https://dezolent.com/"
EXAMPLE = "/stream/do-u-feel-it"
ALBUM = "/stream/albums/desolation-ep"
SITEMAP = b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="urn:image">
<url><loc>https://dezolent.com/stream/do-u-feel-it</loc></url>
<url><loc>https://dezolent.com/stream/do-u-feel-it</loc></url>
<url><loc>https://dezolent.com/stream/albums/desolation-ep</loc></url>
<url><loc>https://dezolent.com/tracks/do-u-feel-it</loc>
<image:image><image:loc>https://dezolent.com/stream/image</image:loc></image:image></url>
<url><loc>https://dezolent.com/stream/another/</loc></url>
<url><loc>https://dezolent.com.evil.test/stream/foreign</loc></url>
<url><loc>http://dezolent.com/stream/insecure</loc></url>
<url><loc>https://dezolent.com/stream/../secret</loc></url>
<url><loc>https://dezolent.com/stream/hidden?t=1</loc></url>
</urlset>"""


class SitemapTests(SimpleTestCase):
    def test_only_exact_same_origin_song_and_album_page_locations(self):
        self.assertEqual(parse_paths(SITEMAP, ORIGIN), [ALBUM, "/stream/another/", EXAMPLE])

    def test_malformed_unsafe_and_empty_documents_are_errors(self):
        for xml in (b"<html/>", b"<urlset>", b"<urlset/>", b"<sitemapindex/>", b"\xff",
                    b'<!DOCTYPE urlset [<!ENTITY url "https://dezolent.com/stream/song">]>'
                    b"<urlset><url><loc>&url;</loc></url></urlset>"):
            with self.subTest(xml=xml[:22]), self.assertRaises(DiscoveryError):
                parse_paths(xml, ORIGIN)

    @patch("portal.fanlink_sites.HTTPSConnection")
    def test_fixed_host_one_request_no_redirect_and_bounded_reads(self, connection):
        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status, response.length = 200, 0
        response.read1.side_effect = [SITEMAP, b""]
        self.assertIn(EXAMPLE, website_paths("dezolent"))
        connection.assert_called_once_with("dezolent.com", timeout=5)
        self.assertEqual(connection.return_value.request.call_args.args, ("GET", "/sitemap.xml"))
        for code in (301, 403, 503):
            response.status = code
            before = connection.return_value.request.call_count
            with self.assertRaises(DiscoveryError):
                website_paths("dezolent")
            self.assertEqual(connection.return_value.request.call_count, before + 1)
        response.status = 200
        response.read1.side_effect = [b"x" * (MAX_BYTES + 1)]
        with self.assertRaises(DiscoveryError):
            website_paths("dezolent")
        response.read1.side_effect = TimeoutError("private details")
        with self.assertRaises(DiscoveryError) as caught:
            website_paths("dezolent")
        self.assertNotIn("private details", str(caught.exception))


class FanlinkPathTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.get(slug="bounced-studio")
        self.artist = Artist.objects.create(organization=self.org, name="Dezolent", slug="test-dezolent",
                                            bootstrap_key="dezolent", management_status="managed")
        self.user = get_user_model().objects.create_user(username="fanlink-editor")
        self.membership = ArtistMembership.objects.create(user=self.user, artist=self.artist, role="editor")
        self.client.force_login(self.user)
        self.song = Recording.objects.create(organization=self.org, title="Do U Feel It?")
        self.release = Release.objects.create(organization=self.org, title="Desolation EP")
        self.grant = ArtistResourceGrant.objects.create(artist=self.artist, recording=self.song, capability="manage")
        ArtistResourceGrant.objects.create(artist=self.artist, release=self.release, capability="manage")
        self.site = Website.objects.create(artist=self.artist, organization=self.org, domain="dezolent.com")
        self.link = FanlinkPage.objects.create(website=self.site, recording=self.song, title=self.song.title,
                                               slug="track-do-u-feel-it")
        self.index = reverse("portal:resources", args=[self.artist.pk, "fanlinks"])
        self.edit = reverse("portal:edit", args=[self.artist.pk, "fanlinks", self.link.pk])
        self.discover = reverse("portal:fanlink-paths", args=[self.artist.pk])
        self.payload = {"website": self.site.pk}

    def test_defaults_are_type_and_site_specific(self):
        self.assertEqual(self.link.resolved_path, EXAMPLE)
        album = FanlinkPage(website=self.site, release=self.release, slug="album-desolation-ep")
        self.assertEqual(album.resolved_path, ALBUM)
        self.link.slug = "album-song"
        self.assertEqual(self.link.resolved_path, "/stream/album-song")
        album.website = Website(domain="other.example")
        self.assertEqual(album.resolved_path, "/stream/album-desolation-ep")
        album.website = Website(domain="other.example@bad.example")
        self.assertEqual(album.website_url, "")

    @patch("portal.fanlink_sites.website_paths")
    def test_real_url_in_list_detail_catalog_search_and_editor_without_network(self, network):
        url = "https://dezolent.com" + EXAMPLE
        for view in (self.index, reverse("portal:detail", args=[self.artist.pk, "fanlinks", self.link.pk]),
                     reverse("portal:recording", args=[self.artist.pk, self.song.pk])):
            self.assertContains(self.client.get(view), f'href="{url}"')
        for query in (EXAMPLE, url):
            self.assertContains(self.client.get(self.index, {"q": query}), url)
        for view in (self.edit, reverse("portal:edit", args=[self.artist.pk, "recordings", self.song.pk])):
            self.assertContains(self.client.get(view), "Load paths from dezolent.com")
        network.assert_not_called()

    @patch("portal.fanlink_sites.website_paths", return_value=[EXAMPLE, ALBUM])
    def test_discover_then_select_and_save_new_draft(self, network):
        preview = self.client.post(self.discover, self.payload)
        network.assert_called_once_with("dezolent")
        self.assertContains(preview, "Matched paths (1)")
        self.assertContains(preview, "Available paths (1)")
        self.assertContains(preview, "Use path")
        self.assertEqual(FanlinkPage.objects.count(), 1)
        self.assertFalse(EditorialChange.objects.exists())
        picker = self.client.post(self.discover, self.payload, HTTP_ACCEPT="application/json")
        self.assertEqual(picker.json()["paths"], [EXAMPLE, ALBUM])
        create = reverse("portal:create", args=[self.artist.pk, "fanlinks"])
        form = self.client.get(create, {"url_path": ALBUM}).context["form"]
        self.assertEqual(form["url_path"].value(), ALBUM)
        self.assertEqual(form["slug"].value(), "desolation-ep")
        response = self.client.post(create, {**self.payload, "url_path": ALBUM, "slug": "desolation-ep",
                                            "title": self.release.title, "release": self.release.pk})
        self.assertEqual(response.status_code, 302)
        created = FanlinkPage.objects.get(release=self.release)
        self.assertEqual((created.resolved_path, created.status), (ALBUM, "draft"))
        self.assertTrue(EditorialChange.objects.filter(object_id=str(created.pk), action="create").exists())

    @patch("portal.fanlink_sites.website_paths", return_value=["/stream/renamed"])
    def test_missing_link_can_be_reassigned_without_changing_identity_and_stale_edits_fail(self, network):
        preview = self.client.post(self.discover, self.payload)
        self.assertContains(preview, "Missing from the sitemap (1)")
        form = self.client.get(self.edit, {"url_path": "/stream/renamed"}).context["form"]
        self.assertEqual(form["url_path"].value(), "/stream/renamed")
        data = {**self.payload, "url_path": "/stream/renamed", "version": form["version"].value(),
                "recording": self.song.pk, "slug": self.link.slug, "title": self.link.title}
        self.assertEqual(self.client.post(self.edit, data).status_code, 302)
        self.assertEqual(self.client.post(self.edit, data).status_code, 409)
        self.link.refresh_from_db()
        self.assertEqual((self.link.slug, self.link.resolved_path), ("track-do-u-feel-it", "/stream/renamed"))
        change = EditorialChange.objects.get(object_id=str(self.link.pk))
        self.assertIn("url_path", change.changed_fields)
        self.assertEqual(network.call_count, 1)

    def test_editor_cannot_replace_site_or_choose_another_workspace_target(self):
        other = Artist.objects.create(organization=self.org, name="Other", slug="other-music")
        website = Website.objects.create(organization=self.org, artist=other, domain="other.example")
        hidden = Recording.objects.create(organization=self.org, title="Other recording")
        form = self.client.get(self.edit).context["form"]
        base = {**self.payload, "url_path": "/listen/song", "version": form["version"].value(),
                "recording": self.song.pk, "slug": self.link.slug, "title": self.song.title}
        for change in ({"website": website.pk}, {"recording": hidden.pk}, {"url_path": "//bad.test/x"}):
            response = self.client.post(self.edit, {**base, **change})
            self.assertTrue(response.context["form"].errors)
        self.link.refresh_from_db()
        self.assertEqual((self.link.website, self.link.recording, self.link.url_path), (self.site, self.song, ""))

    def test_reject_unsafe_or_ambiguous_paths(self):
        other = FanlinkPage(website=self.site, recording=self.song, slug="another", title="Another")
        for path in ("https://other.test/abs", "//other.test", "/../test", "/%2e%2e", "/stream//test",
                     "/test#fragment", "/test?preview=1", "/test\\x", EXAMPLE):
            other.url_path = path
            with self.subTest(path=path), self.assertRaises(ValidationError):
                other.save()
        other.url_path = "/listen/song/"
        other.save()
        self.assertEqual(other.website_url, "https://dezolent.com/listen/song/")
        self.link.url_path = other.url_path
        with self.assertRaises(ValidationError):
            self.link.save()

    @patch("portal.fanlink_sites.website_paths")
    def test_no_fetch_for_wrong_site_or_role(self, network):
        self.assertEqual(self.client.get(self.discover).status_code, 405)
        self.assertEqual(self.client.post(self.discover, {"website": "https://other.test"}).status_code, 404)
        self.membership.role = "viewer"
        self.membership.save()
        self.assertNotContains(self.client.get(self.index), "Pull from website")
        self.assertEqual(self.client.post(self.discover, self.payload).status_code, 403)
        self.membership.delete()
        self.assertEqual(self.client.post(self.discover, self.payload).status_code, 404)
        network.assert_not_called()

    @patch("portal.fanlink_sites.website_paths", return_value=[EXAMPLE])
    def test_read_only_grant_hides_editing_and_private_label(self, network):
        self.grant.capability = "read"
        self.grant.save()
        self.assertNotContains(self.client.post(self.discover, self.payload), self.song.title)
        self.assertEqual(self.client.get(self.edit).status_code, 404)

    @patch("portal.fanlink_sites.website_paths", side_effect=DiscoveryError("Sitemap unavailable"))
    def test_discovery_failure_does_not_change_catalog(self, network):
        response = self.client.post(self.discover, self.payload)
        self.assertContains(response, "Sitemap unavailable", status_code=502)
        self.link.refresh_from_db()
        self.assertEqual(self.link.url_path, "")
        self.assertFalse(EditorialChange.objects.exists())
