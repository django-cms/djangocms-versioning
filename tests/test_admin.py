import datetime
import warnings
from collections import OrderedDict
from unittest import skip, skipUnless
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from bs4 import BeautifulSoup
from cms import __version__ as cms_version
from cms.admin.utils import GrouperModelAdmin
from cms.api import create_page
from cms.models import PageContent, PagePermission
from cms.models.permissionmodels import ACCESS_PAGE
from cms.test_utils.testcases import CMSTestCase
from cms.toolbar.utils import get_object_edit_url, get_object_preview_url
from cms.utils import get_language_from_request
from cms.utils.conf import get_cms_setting
from cms.utils.helpers import is_editable_model
from cms.utils.urlutils import admin_reverse
from django.apps import apps
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.utils import flatten_fieldsets
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory
from django.test.utils import ignore_warnings, override_script_prefix
from django.urls import reverse
from django.utils.html import escape
from django.utils.http import urlencode
from django.utils.timezone import now
from django.utils.translation import override
from freezegun import freeze_time
from packaging.version import Version as PackageVersion

import djangocms_versioning.helpers
from djangocms_versioning import constants, helpers, versionables
from djangocms_versioning.admin import (
    ExtendedVersionAdminMixin,
    VersionAdmin,
    VersionChangeList,
    VersioningAdminMixin,
)
from djangocms_versioning.cms_config import VersioningCMSConfig
from djangocms_versioning.helpers import (
    register_versionadmin_proxy,
    replace_admin_for_models,
    version_list_url,
    versioning_admin_factory,
)
from djangocms_versioning.models import StateTracking, Version
from djangocms_versioning.test_utils import factories
from djangocms_versioning.test_utils.blogpost.cms_config import BlogpostCMSConfig
from djangocms_versioning.test_utils.blogpost.models import BlogContent, BlogPost
from djangocms_versioning.test_utils.factories import (
    BlogContentFactory,
    BlogPostFactory,
    BlogPostVersionFactory,
    PollVersionFactory,
)
from djangocms_versioning.test_utils.incorrectly_configured_blogpost.models import (
    IncorrectBlogContent,
)
from djangocms_versioning.test_utils.polls.cms_config import PollsCMSConfig
from djangocms_versioning.test_utils.polls.models import Answer, Poll, PollContent

if not hasattr(CMSTestCase, "assertQuerySetEqual"):
    # Django < 4.2
    CMSTestCase.assertQuerySetEqual = CMSTestCase.assertQuerysetEqual

# Requesting a specific content object by primary key was added to ``GrouperModelAdmin``
# in django-cms 5.1; on the older versions this package still supports there is no such
# query parameter, and the grouper admin always shows the latest content object.
CMS_SUPPORTS_CONTENT_PK_URL_PARAM = hasattr(GrouperModelAdmin, "content_pk_url_param")


class BaseStateTestCase(CMSTestCase):
    def assertRedirectsToVersionList(self, response, version):
        parsed = urlparse(response.url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            parsed.path,
            self.get_admin_url(version.versionable.version_model_proxy, "changelist"),
        )
        self.assertEqual(
            {k: v[0] for k, v in parse_qs(parsed.query).items()},
            {
                "poll": str(version.content.poll.pk),
                "language": version.content.language,
            },
        )

    def assertRedirectsToPreview(self, response, version):
        parsed = urlparse(response.url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            parsed.path,
            helpers.get_preview_url(version.content),
        )

    def assertRedirectsToPublished(self, response, version):
        if hasattr(version.content, "get_absolute_url"):
            published_url = version.content.get_absolute_url()
        else:
            published_url = helpers.get_preview_url(version.content)
        parsed = urlparse(response.url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            parsed.path,
            published_url,
        )


class AdminVersioningTestCase(CMSTestCase):
    def test_admin_factory(self):
        """Test that `versioning_admin_factory` creates a class based on
        provided admin class
        """
        admin_class = type("TestAdmin", (admin.ModelAdmin,), {})
        mixin = type("Mixin", (), {})

        new_admin_class = versioning_admin_factory(admin_class, mixin)
        mro = new_admin_class.mro()

        # both base classes are used
        self.assertTrue(issubclass(new_admin_class, admin_class))
        self.assertTrue(issubclass(new_admin_class, mixin))

        # mixin takes precedence over user-defined class
        self.assertLess(mro.index(mixin), mro.index(admin_class))


class AdminReplaceVersioningTestCase(CMSTestCase):
    def setUp(self):
        self.model = Poll
        self.site = admin.AdminSite()
        self.admin_class = type("TestAdmin", (admin.ModelAdmin,), {})

    def test_replace_admin_on_unregistered_model(self):
        """Test that calling `replace_admin_for_models` with a model that
        isn't registered in admin is a no-op.
        """
        mixin = type("Mixin", (), {})
        replace_admin_for_models([(self.model, mixin)], self.site)

        self.assertNotIn(self.model, self.site._registry)

    def test_replace_admin_on_registered_models_default_site(self):
        mixin = type("Mixin", (), {})

        with patch.object(
            djangocms_versioning.helpers, "_replace_admin_for_model"
        ) as mock:
            replace_admin_for_models([(PollContent, mixin)])

        mock.assert_called_with(admin.site._registry[PollContent], mixin)

    def test_replace_admin_on_registered_models(self):
        self.site.register(self.model, self.admin_class)
        self.site.register(Answer, self.admin_class)
        models = [self.model, Answer]

        replace_admin_for_models(
            [(model, VersioningAdminMixin) for model in models], self.site
        )

        for model in models:
            self.assertIn(model, self.site._registry)
            self.assertIn(self.admin_class, self.site._registry[model].__class__.mro())
            self.assertIn(
                VersioningAdminMixin, self.site._registry[model].__class__.mro()
            )

    def test_replace_default_admin_on_registered_model(self):
        """Test that registering a model without specifying own
        ModelAdmin class still results in overridden admin class.
        """
        self.site.register(self.model)

        replace_admin_for_models([(self.model, VersioningAdminMixin)], self.site)

        self.assertIn(self.model, self.site._registry)
        self.assertIn(
            VersioningAdminMixin, self.site._registry[self.model].__class__.mro()
        )

    def test_replace_admin_again(self):
        """Test that, if a model's admin class already subclasses
        VersioningAdminMixin, nothing happens.
        """
        version_admin = versioning_admin_factory(self.admin_class, VersioningAdminMixin)
        self.site.register(self.model, version_admin)

        replace_admin_for_models([(self.model, VersioningAdminMixin)], self.site)

        self.assertIn(self.model, self.site._registry)
        self.assertEqual(self.site._registry[self.model].__class__, version_admin)


class AdminAddVersionTestCase(CMSTestCase):
    def _get_admin_class_obj(self, content_model):
        """Helper method to set up a model admin class that derives
        from VersioningAdminMixin
        """
        admin_class = type(
            "VersioningModelAdmin", (VersioningAdminMixin, admin.ModelAdmin), {}
        )
        admin_site = admin.AdminSite()
        return admin_class(model=content_model, admin_site=admin_site)

    def test_poll_version_is_added_for_change_false(self):
        model_admin = self._get_admin_class_obj(PollContent)
        with freeze_time("2011-01-06"):
            pc1 = factories.PollContentFactory.build(poll=factories.PollFactory())
            request = RequestFactory().get("/admin/polls/pollcontent/")
            request.user = factories.UserFactory()
            model_admin.save_model(request, pc1, form=None, change=False)
            check_obj = Version.objects.get(
                content_type=ContentType.objects.get_for_model(pc1), object_id=pc1.pk
            )
            self.assertTrue(check_obj)
            self.assertEqual(
                check_obj.created, datetime.datetime(2011, 1, 6)
            )

    def test_poll_version_is_not_added_for_change_true(self):
        model_admin = self._get_admin_class_obj(PollContent)
        pc2 = factories.PollContentFactory()
        request = RequestFactory().get("/admin/polls/pollcontent/")
        model_admin.save_model(request, pc2, form=None, change=True)
        check_obj_exist = Version.objects.filter(
            content_type=ContentType.objects.get_for_model(pc2), object_id=pc2.pk
        ).exists()
        self.assertFalse(check_obj_exist)

    def test_blogpost_version_is_added_for_change_false(self):
        model_admin = self._get_admin_class_obj(BlogContent)
        bc1 = factories.BlogContentFactory.build(blogpost=factories.BlogPostFactory())
        request = RequestFactory().get("/admin/blogposts/blogcontent/")
        request.user = factories.UserFactory()
        model_admin.save_model(request, bc1, form=None, change=False)
        check_obj_exist = Version.objects.filter(
            content_type=ContentType.objects.get_for_model(bc1), object_id=bc1.pk
        ).exists()
        self.assertTrue(check_obj_exist)

    def test_blogpost_version_is_not_added_for_change_true(self):
        model_admin = self._get_admin_class_obj(BlogContent)
        bc2 = factories.BlogContentFactory()
        request = RequestFactory().get("/admin/blogposts/blogcontent/")
        model_admin.save_model(request, bc2, form=None, change=True)
        check_obj_exist = Version.objects.filter(
            content_type=ContentType.objects.get_for_model(bc2), object_id=bc2.pk
        ).exists()
        self.assertFalse(check_obj_exist)


class ContentAdminChangelistTestCase(CMSTestCase):
    def _get_admin_class_obj(self, content_model):
        """Helper method to set up a model admin class that derives
        from VersioningAdminMixin
        """
        admin_class = type(
            "VersioningModelAdmin", (VersioningAdminMixin, admin.ModelAdmin), {}
        )
        admin_site = admin.AdminSite()
        return admin_class(model=content_model, admin_site=admin_site)

    def test_only_fetches_latest_content_records(self):
        """Returns content records of the latest content
        """
        poll1 = factories.PollFactory()
        poll2 = factories.PollFactory()
        # Make sure django sets the created date far in the past
        with freeze_time("2014-01-01"):
            factories.PollContentWithVersionFactory.create_batch(2, poll=poll1, language="en")
            factories.PollContentWithVersionFactory(poll=poll2, language="en")
        # For these the created date will be now
        poll_content1 = factories.PollContentWithVersionFactory(poll=poll1, language="en")
        poll_content2 = factories.PollContentWithVersionFactory(poll=poll2, language="en")
        poll_content3 = factories.PollContentWithVersionFactory(language="en")

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(PollContent, "changelist"))

        self.assertQuerySetEqual(
            response.context["cl"].queryset,
            [poll_content1.pk, poll_content2.pk, poll_content3.pk],
            transform=lambda x: x.pk,
            ordered=False,
        )

    def test_records_filtering_is_generic(self):
        """Check there's nothing specific to polls hardcoded in
        VersioningChangeListMixin.get_queryset. This repeats a similar test
        for PollContent, but using BlogContent instead.
        """
        post = factories.BlogPostFactory()
        # Make sure django sets the created date far in the past
        with freeze_time("2016-06-06"):
            factories.BlogContentWithVersionFactory(blogpost=post)
        # For these the created date will be now
        blog_content1 = factories.BlogContentWithVersionFactory(blogpost=post)
        blog_content2 = factories.BlogContentWithVersionFactory()

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(BlogContent, "changelist"))

        self.assertQuerySetEqual(
            response.context["cl"].queryset,
            [blog_content1.pk, blog_content2.pk],
            transform=lambda x: x.pk,
            ordered=False,
        )

    def test_default_changelist_view_language_on_polls_with_language_content(self):
        """A multilingual model shows the correct values when
        language filters / additional grouping values are set
        using the default content changelist overriden by VersioningChangeListMixin
        """
        changelist_url = self.get_admin_url(PollContent, "changelist")
        poll = factories.PollFactory()
        en_version1 = factories.PollVersionFactory(content__poll=poll, content__language="en")
        fr_version1 = factories.PollVersionFactory(content__poll=poll, content__language="fr")

        with self.login_user_context(self.get_superuser()):
            en_response = self.client.get(changelist_url, {"language": "en", "poll": poll.pk})
            fr_response = self.client.get(changelist_url, {"language": "fr", "poll": poll.pk})

        # English values checked
        self.assertEqual(200, en_response.status_code)
        self.assertEqual(1, en_response.context["cl"].queryset.count())
        self.assertEqual(en_version1.content, en_response.context["cl"].queryset.first())
        # French values checked
        self.assertEqual(200, fr_response.status_code)
        self.assertEqual(1, fr_response.context["cl"].queryset.count())
        self.assertEqual(fr_version1.content, fr_response.context["cl"].queryset.first())

    def test_additional_grouping_fields_got_from_admin_method(self):
        """If the admin has a method called ``get_{field}_from_request`` this method
        is called to get the additional grouping field ``field``"""

        from djangocms_versioning.test_utils.polls.admin import PollContentAdmin

        PollContentAdmin.get_language_from_request = lambda self, request: get_language_from_request(request)

        changelist_url = self.get_admin_url(PollContent, "changelist")
        poll = factories.PollFactory()
        factories.PollVersionFactory(content__poll=poll, content__language="en")

        patch_string = "djangocms_versioning.test_utils.polls.admin.PollContentAdmin.get_language_from_request"
        with patch(patch_string) as mock:
            with self.login_user_context(self.get_superuser()):
                self.client.get(changelist_url, {"language": "en"})

        mock.assert_called()


class AdminRegisterVersionTestCase(CMSTestCase):
    def test_register_version_admin(self):
        """Test that a model admin based on VersionAdmin class is registered
        for specified VersionableItem
        """
        site = admin.AdminSite()

        versionable = Mock(spec=[], version_model_proxy=Version, grouper_model=Poll)
        register_versionadmin_proxy(versionable, site)

        self.assertIn(Version, site._registry)
        self.assertIn(VersionAdmin, site._registry[Version].__class__.mro())

    @ignore_warnings(module="djangocms_versioning.helpers")
    def test_register_version_admin_again(self):
        """Test that attempting to register a proxy model again
        doesn't do anything.
        """
        existing_admin = type("TestAdmin", (admin.ModelAdmin,), {})
        site = admin.AdminSite()
        site.register(Version, existing_admin)
        versionable = Mock(spec=[], version_model_proxy=Version, grouper_model=Poll)

        with patch.object(site, "register") as mock:
            with pytest.warns(UserWarning):
                register_versionadmin_proxy(versionable, site)

        mock.assert_not_called()

    def test_register_versionadmin_proxy_warning(self):
        existing_admin = type("TestAdmin", (admin.ModelAdmin,), {})
        site = admin.AdminSite()
        site.register(Version, existing_admin)
        versionable = Mock(spec=[], version_model_proxy=Version, grouper_model=Poll)

        with patch.object(warnings, "warn") as mock:
            register_versionadmin_proxy(versionable, site)
        message = f"{Version!r} is already registered with admin."
        mock.assert_called_with(message, UserWarning, stacklevel=2)


class VersionAdminTestCase(CMSTestCase):
    def setUp(self):
        self.site = admin.AdminSite()
        self.site.register(Version, VersionAdmin)

    def test_get_changelist(self):
        self.assertEqual(
            self.site._registry[Version].get_changelist(
                RequestFactory().get("/admin/")
            ),
            VersionChangeList,
        )

    @skip("Prefetching is disabled")
    def test_queryset_content_prefetching(self):
        factories.PollVersionFactory.create_batch(4)
        with self.assertNumQueries(2):
            qs = self.site._registry[Version].get_queryset(RequestFactory().get("/"))
            for version in qs:
                version.content  # noqa B018
        self.assertTrue(qs._prefetch_done)
        self.assertIn("content", qs._prefetch_related_lookups)

    def _content_link(self, version):
        """``VersionAdmin.content_link`` is deprecated but still tested."""
        with pytest.warns(DeprecationWarning):
            return self.site._registry[Version].content_link(version)

    def test_content_link_editable_object(self):
        """
        The link returned is the change url for an editable object
        """
        version = factories.PageVersionFactory(content__title="mypage")
        preview_url = helpers.get_preview_url(version.content)
        self.assertEqual(
            self._content_link(version),
            f'<a target="_top" class="js-close-sideframe" href="{preview_url}">{version.content}</a>',
        )

    def test_content_link_non_editable_object_with_preview_url(self):
        """
        The link returned is the preview url for a non-editable object with preview url config in versionable
        """
        version = factories.PollVersionFactory(content__text="test4")
        self.assertEqual(
            self._content_link(version),
            '<a target="_top" class="js-close-sideframe" href="{url}">{label}</a>'.format(
                url=f"/en/admin/polls/pollcontent/{version.content.pk}/preview/", label="test4"
            ),
        )

    def test_content_link_for_non_editable_object_with_no_preview_url(self):
        """
        The link returned is the change url for a non-editable object
        """
        version = factories.BlogPostVersionFactory(content__text="test4")
        expected_url = f"/en/admin/blogpost/blogcontent/{version.content.pk}/change/"
        self.assertFalse(is_editable_model(version))
        self.assertEqual(
            self._content_link(version),
            '<a target="_top" class="js-close-sideframe" href="{url}">{label}</a>'.format(
                url=expected_url, label="test4"
            ),
        )

    def test_content_link_for_editable_object_with_no_preview_url(self):
        """
        The link returned is the object preview url for a editable object
        """
        version = factories.PageVersionFactory(content__title="test5")
        with patch.object(helpers, "is_editable_model", return_value=True):
            with override(version.content.language):
                url = get_object_preview_url(version.content, language=version.content.language)
                label = version.content
                self.assertEqual(
                    self._content_link(version),
                    f'<a target="_top" class="js-close-sideframe" href="{url}">{label}</a>',
                )


class VersionAdminActionsTestCase(CMSTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]
        self.version_admin = admin.site._registry[self.versionable.version_model_proxy]

    def test_edit_action_link_enabled_state(self):
        """
        The edit action is active, a user can follow a link
        """
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        expected_disabled_control = "inactive"
        expected_href = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", version.pk
        )

        edit_link = self.version_admin._get_edit_link(
            version, request, disabled=False
        )
        soup = BeautifulSoup(str(edit_link), features="lxml")
        actual_link = soup.find("a")
        actual_disabled_control = actual_link.get("class")
        actual_href = actual_link.get("href")

        self.assertIn(expected_href, actual_href)
        self.assertNotIn(expected_disabled_control, actual_disabled_control)

    def test_edit_action_link_disabled_state(self):
        """
        The edit action is disabled, a user cannot follow a link
        """
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        expected_disabled_control = "inactive"
        expected_href = None

        edit_link = self.version_admin._get_edit_link(
            version, request, disabled=True
        )
        soup = BeautifulSoup(str(edit_link), features="lxml")
        actual_link = soup.find("a")
        actual_disabled_control = actual_link.get("class")
        actual_href = actual_link.get("href")

        self.assertIn(expected_disabled_control, actual_disabled_control)
        # No href should be present in the edit link when it is disabled
        self.assertEqual(expected_href, actual_href)

    def test_revert_action_link_enable_state(self):
        """
        The revert action is active
        """
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        user = self.get_superuser()
        request = RequestFactory().get("/admin/polls/pollcontent/")
        version.created_by = request.user = user
        actual_enabled_control = self.version_admin._get_revert_link(version, request)
        draft_revert_url = self.get_admin_url(
            self.versionable.version_model_proxy, "revert", version.pk
        )
        expected_enabled_state = (
            '<a class="btn cms-form-get-method '
            'cms-action-btn '
            'cms-action-revert '
            'js-action '
            'js-keep-sideframe" '
            f'href="{draft_revert_url}" '
            'title="Revert">'
        )
        self.assertIn(expected_enabled_state, actual_enabled_control.replace("\n", ""))

    def test_revert_action_link_for_draft_state(self):
        """
        The revert url should be null for draft state
        """
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        actual_disabled_control = self.version_admin._get_revert_link(version, request)
        expected_disabled_control = ""
        self.assertIn(
            expected_disabled_control, actual_disabled_control.replace("\n", "")
        )

    def test_revert_action_link_for_published_state(self):
        """
        The revert url should be null for unpublished state
        """
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        actual_disabled_control = self.version_admin._get_revert_link(version, request)
        expected_disabled_control = ""
        self.assertIn(
            expected_disabled_control, actual_disabled_control.replace("\n", "")
        )

    def test_discard_version_through_post_action(self):
        """
        Discard the last version redirects to changelist
        """
        version = factories.PollVersionFactory(state=constants.DRAFT)
        draft_discard_url = self.get_admin_url(
            self.versionable.version_model_proxy, "discard", version.pk
        )
        request = RequestFactory().post(draft_discard_url, {"discard": "1"})
        request.user = self.get_superuser()

        request.session = "session"
        messages = FallbackStorage(request)
        request._messages = messages

        redirect = self.version_admin.discard_view(request, str(version.pk))
        changelist_url = helpers.get_admin_url(version.content.__class__, "changelist")

        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(redirect.url, changelist_url)

    def test_discard_action_link_enabled_state(self):
        """
        The edit action is active
        """
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        draft_discard_url = self.get_admin_url(
            self.versionable.version_model_proxy, "discard", version.pk
        )
        # Discarding from the version list returns to the version list
        draft_discard_url += "?" + urlencode({"next": version_list_url(version.content)})
        draft_discard_url = escape(draft_discard_url)

        actual_enabled_control = self.version_admin._get_discard_link(version, request)

        expected_enabled_state = (
            '<a class="btn cms-form-get-method '
            'cms-action-btn '
            'cms-action-discard '
            'js-action '
            'js-keep-sideframe" '
            f'href="{draft_discard_url}" '
            'title="Discard">'
        )
        self.assertIn(expected_enabled_state, actual_enabled_control.replace("\n", ""))

    def test_discard_action_link_for_archive_state(self):
        """
        The revert url should be null for archive state
        """
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        actual_disabled_control = self.version_admin._get_discard_link(version, request)
        expected_disabled_control = ""
        self.assertIn(
            expected_disabled_control, actual_disabled_control.replace("\n", "")
        )

    def test_discard_action_link_for_unpublished_state(self):
        """
        The revert url should be null for unpublished state
        """
        version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        actual_disabled_control = self.version_admin._get_discard_link(version, request)
        expected_disabled_control = ""
        self.assertIn(
            expected_disabled_control, actual_disabled_control.replace("\n", "")
        )

    def test_discard_action_link_for_published_state(self):
        """
        The revert url should be null for unpublished state
        """
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        actual_disabled_control = self.version_admin._get_discard_link(version, request)
        expected_disabled_control = ""
        self.assertIn(
            expected_disabled_control, actual_disabled_control.replace("\n", "")
        )

    def test_revert_action_link_for_archive_state(self):
        """
        The revert url should be null for unpublished state
        """
        version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        user = self.get_superuser()
        archive_version = version.copy(user)
        archive_version.archive(user)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = user
        actual_disabled_control = self.version_admin._get_revert_link(
            archive_version, request
        )
        draft_revert_url = self.get_admin_url(
            self.versionable.version_model_proxy, "revert", archive_version.pk
        )
        expected_disabled_control = (
            '<a class="btn cms-form-get-method cms-action-btn '
            'cms-action-revert '
            'js-action '
            'js-keep-sideframe" '
            f'href="{draft_revert_url}" '
            'title="Revert">'
            '<span class="cms-icon cms-icon-undo"></span>'
            '</a>'
        )

        self.assertIn(
            expected_disabled_control, actual_disabled_control.replace("\n", "")
        )

    def test_edit_action_link_sideframe_editing_disabled_state(self):
        """
        Sideframe editing is disabled for objects with placeholders i.e. PageContent
        """
        version = factories.PageVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/")
        request.user = self.get_superuser()
        expected_sideframe_open_control = "js-keep-sideframe"
        expected_sideframe_close_control = "js-close-sideframe"
        expected_href = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", version.pk
        )

        edit_link = self.version_admin._get_edit_link(
            version, request, disabled=False
        )
        soup = BeautifulSoup(str(edit_link), features="lxml")
        actual_link = soup.find("a")
        actual_sideframe_control = actual_link.get("class")
        actual_href = actual_link.get("href")

        self.assertIn(expected_href, actual_href)
        self.assertNotIn(expected_sideframe_open_control, actual_sideframe_control)
        self.assertIn(expected_sideframe_close_control, actual_sideframe_control)

    def test_edit_action_link_sideframe_editing_enabled_state(self):
        """
        Sideframe editing is enabled for all other objects without placeholders.
        """
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        expected_sideframe_open_control = "js-keep-sideframe"
        expected_sideframe_close_control = "js-close-sideframe"
        expected_href = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", version.pk
        )

        edit_link = self.version_admin._get_edit_link(
            version, request, disabled=False
        )
        soup = BeautifulSoup(str(edit_link), features="lxml")
        actual_link = soup.find("a")
        actual_sideframe_control = actual_link.get("class")
        actual_href = actual_link.get("href")

        self.assertIn(expected_href, actual_href)
        self.assertIn(expected_sideframe_open_control, actual_sideframe_control)
        self.assertNotIn(expected_sideframe_close_control, actual_sideframe_control)

    def test_preview_action_link_sideframe_editing_disabled_state(self):
        """
        The preview action closes the sideframe for objects with
        placeholders i.e. PageContent
        """
        version = factories.PageVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/")
        request.user = self.get_superuser()

        preview_link = self.version_admin._get_preview_link(version, request)
        soup = BeautifulSoup(str(preview_link), features="lxml")
        actual_sideframe_control = soup.find("a").get("class")

        self.assertNotIn("js-keep-sideframe", actual_sideframe_control)
        self.assertIn("js-close-sideframe", actual_sideframe_control)

    def test_preview_action_link_sideframe_editing_enabled_state(self):
        """
        The preview action keeps the sideframe open for all other objects
        without placeholders
        """
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()

        preview_link = self.version_admin._get_preview_link(version, request)
        soup = BeautifulSoup(str(preview_link), features="lxml")
        actual_link = soup.find("a")
        actual_sideframe_control = actual_link.get("class")

        self.assertIn("js-keep-sideframe", actual_sideframe_control)
        self.assertNotIn("js-close-sideframe", actual_sideframe_control)
        # The custom preview url registered for polls is still used
        self.assertEqual(actual_link.get("href"), version.content.get_preview_url())


class ExtendedVersionAdminActionsSideframeTestCase(CMSTestCase):
    """The preview and edit action buttons rendered by the
    ExtendedVersionAdminMixin keep the sideframe open for models edited in
    the admin and only close it for frontend-editable models, i.e. models
    with placeholders (issue #528).
    """

    def setUp(self):
        self.poll_content_admin = admin.site._registry[PollContent]
        page_content_admin_class = type(
            "PageContentExtendedVersionAdmin",
            (ExtendedVersionAdminMixin, admin.ModelAdmin),
            {},
        )
        self.page_content_admin = page_content_admin_class(PageContent, admin.site)
        self.request = RequestFactory().get("/")
        self.request.user = self.get_superuser()

    def _get_link_classes(self, rendered_button):
        soup = BeautifulSoup(str(rendered_button), features="lxml")
        return soup.find("a").get("class")

    def test_preview_action_link_keeps_sideframe_for_sideframe_editable_model(self):
        version = factories.PollVersionFactory(state=constants.PUBLISHED)

        preview_link = self.poll_content_admin._get_preview_link(
            version.content, self.request
        )
        soup = BeautifulSoup(str(preview_link), features="lxml")
        actual_link = soup.find("a")
        actual_sideframe_control = actual_link.get("class")

        self.assertIn("js-keep-sideframe", actual_sideframe_control)
        self.assertNotIn("js-close-sideframe", actual_sideframe_control)
        # The custom preview url of the content model is still used
        self.assertEqual(actual_link.get("href"), version.content.get_preview_url())

    def test_preview_action_link_closes_sideframe_for_frontend_editable_model(self):
        version = factories.PageVersionFactory(state=constants.PUBLISHED)

        preview_link = self.page_content_admin._get_preview_link(
            version.content, self.request
        )
        actual_sideframe_control = self._get_link_classes(preview_link)

        self.assertNotIn("js-keep-sideframe", actual_sideframe_control)
        self.assertIn("js-close-sideframe", actual_sideframe_control)

    def test_edit_action_link_keeps_sideframe_for_sideframe_editable_model(self):
        version = factories.PollVersionFactory(state=constants.DRAFT)

        edit_link = self.poll_content_admin._get_edit_link(
            version.content, self.request
        )
        actual_sideframe_control = self._get_link_classes(edit_link)

        self.assertIn("js-keep-sideframe", actual_sideframe_control)
        self.assertNotIn("js-close-sideframe", actual_sideframe_control)

    def test_edit_action_link_closes_sideframe_for_frontend_editable_model(self):
        version = factories.PageVersionFactory(state=constants.DRAFT)

        edit_link = self.page_content_admin._get_edit_link(
            version.content, self.request
        )
        actual_sideframe_control = self._get_link_classes(edit_link)

        self.assertNotIn("js-keep-sideframe", actual_sideframe_control)
        self.assertIn("js-close-sideframe", actual_sideframe_control)

    def test_new_draft_action_link_keeps_sideframe_for_sideframe_editable_model(self):
        """For a published version the edit action renders as "New Draft";
        creating the draft must also keep the sideframe open for models
        edited in the admin."""
        version = factories.PollVersionFactory(state=constants.PUBLISHED)

        edit_link = self.poll_content_admin._get_edit_link(
            version.content, self.request
        )
        soup = BeautifulSoup(str(edit_link), features="lxml")
        actual_link = soup.find("a")
        actual_sideframe_control = actual_link.get("class")

        self.assertEqual(actual_link.get("title"), "New Draft")
        self.assertIn("js-keep-sideframe", actual_sideframe_control)
        self.assertNotIn("js-close-sideframe", actual_sideframe_control)


class StateActionsTestCase(CMSTestCase):
    def test_archive_in_state_actions_for_draft_version(self):
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        archive_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_archive", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertIn(archive_url, state_actions)

    def test_archive_not_in_state_actions_for_archived_version(self):
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        archive_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_archive", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(archive_url, state_actions)

    def test_archive_not_in_state_actions_for_published_version(self):
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        archive_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_archive", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(archive_url, state_actions)

    def test_archive_not_in_state_actions_for_unpublished_version(self):
        version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        archive_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_archive", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(archive_url, state_actions)

    def test_publish_in_state_actions_for_draft_version(self):
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        publish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_publish", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertIn(publish_url, state_actions)

    def test_publish_not_in_state_actions_for_archived_version(self):
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        publish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_publish", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(publish_url, state_actions)

    def test_publish_not_in_state_actions_for_published_version(self):
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        publish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_publish", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(publish_url, state_actions)

    def test_publish_not_in_state_actions_for_unpublished_version(self):
        version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        publish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_publish", args=(version.pk,)
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(publish_url, state_actions)

    def test_unpublish_in_state_actions_for_published_version(self):
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        unpublish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_unpublish",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertIn(unpublish_url, state_actions)

    def test_unpublish_not_in_state_actions_for_archived_version(self):
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        unpublish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_unpublish",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(unpublish_url, state_actions)

    def test_unpublish_not_in_state_actions_for_unpublished_version(self):
        version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        unpublish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_unpublish",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(unpublish_url, state_actions)

    def test_unpublish_not_in_state_actions_for_draft_version(self):
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        unpublish_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_unpublish",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(unpublish_url, state_actions)

    def test_edit_in_state_actions_for_draft_version(self):
        version = factories.PollVersionFactory(state=constants.DRAFT)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        edit_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_edit_redirect",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertIn(edit_url, state_actions)

    def test_edit_not_in_state_actions_for_archived_version(self):
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        edit_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_edit_redirect",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(edit_url, state_actions)

    def test_edit_in_state_actions_for_published_version(self):
        version = factories.PollVersionFactory(state=constants.PUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = self.get_superuser()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        edit_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_edit_redirect",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)
        self.assertEqual(constants.PUBLISHED, version.state)
        self.assertIn(edit_url, state_actions)

    def test_edit_not_in_state_actions_for_published_version_when_draft_exists(self):
        version = factories.PollVersionFactory(
            state=constants.PUBLISHED, content__language="en"
        )
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        factories.PollVersionFactory(
            state=constants.DRAFT,
            content__poll=version.content.poll,
            content__language="en",
        )
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        edit_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_edit_redirect",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(edit_url, state_actions)

    def test_edit_not_in_state_actions_for_unpublished_version(self):
        version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        request = RequestFactory().get("/admin/polls/pollcontent/")
        request.user = factories.UserFactory()
        # Get the version model proxy from the main admin site
        # Trying to test this on the plain Version model throws exceptions
        version_model_proxy = [
            i for i in admin.site._registry if i.__name__ == "PollContentVersion"
        ][0]
        edit_url = reverse(
            "admin:djangocms_versioning_pollcontentversion_edit_redirect",
            args=(version.pk,),
        )

        state_actions = admin.site._registry[version_model_proxy].get_admin_list_actions(
            request
        )(version)

        self.assertNotIn(edit_url, state_actions)


class VersionAdminViewTestCase(CMSTestCase):
    def setUp(self):
        self.superuser = self.get_superuser()
        self.versionable = PollsCMSConfig.versioning[0]

    def test_version_adding_is_disabled(self):
        with self.login_user_context(self.superuser):
            response = self.client.get(
                self.get_admin_url(self.versionable.version_model_proxy, "add")
            )
        self.assertEqual(response.status_code, 403)

    def test_version_editing_readonly_fields(self):
        version = factories.PollVersionFactory(content__text="test5")
        with self.login_user_context(self.superuser):
            response = self.client.get(
                self.get_admin_url(
                    self.versionable.version_model_proxy, "change", version.pk
                )
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["adminform"].fieldsets[0][1]["fields"],
            response.context["adminform"].readonly_fields,
        )

    def test_version_deleting_is_disabled(self):
        with self.login_user_context(self.superuser):
            response = self.client.get(
                self.get_admin_url(self.versionable.version_model_proxy, "delete", 1)
            )
        self.assertEqual(response.status_code, 403)


class GrouperFormViewTestCase(CMSTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]

    def test_grouper_view_denies_staff_user_without_permissions(self):
        factories.PollVersionFactory(content__poll__name="hidden poll")
        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(
                self.get_admin_url(self.versionable.version_model_proxy, "grouper")
            )
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, "hidden poll", status_code=403)

    def _assert_grouper_view_allowed(self, codename):
        factories.PollVersionFactory(content__poll__name="visible poll")
        url = self.get_admin_url(self.versionable.version_model_proxy, "grouper")
        user = self.get_staff_user_with_no_permissions()
        self.add_permission(user, codename)
        with self.login_user_context(user):
            response = self.client.get(url)
        self.assertContains(response, "visible poll")

    def test_grouper_view_allows_staff_user_with_view_permission(self):
        self._assert_grouper_view_allowed("view_pollcontentversion")

    def test_grouper_view_allows_staff_user_with_change_permission(self):
        self._assert_grouper_view_allowed("change_pollcontentversion")

    def test_grouper_view_requires_staff_permissions_(self):
        url = self.get_admin_url(self.versionable.version_model_proxy, "grouper")
        with self.login_user_context(self.get_standard_user()):
            response = self.client.get(url)

        self.assertRedirects(response, admin_reverse("login") + "?next=" + url)


class ArchiveViewTestCase(BaseStateTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]

    def test_archive_view_sets_modified_time(self):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )
        user = self.get_superuser()
        with freeze_time("2999-01-11 00:00:00", tz_offset=0), self.login_user_context(
            user
        ):
            self.client.post(url)

        # Refresh object after update
        poll_version.refresh_from_db(fields=["modified"])
        # check modified time is updated as freeze time
        self.assertEqual(
            poll_version.modified,
            datetime.datetime(2999, 1, 11, 00, 00, 00),
        )

    def test_archive_view_doesnt_allow_user_without_staff_permissions(self):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )
        with self.login_user_context(self.get_standard_user()):
            response = self.client.post(url)

        self.assertRedirects(response, admin_reverse("login") + "?next=" + url)
        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.DRAFT)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @freeze_time(None)
    @patch("django.contrib.admin.ModelAdmin.message_user")
    def test_archive_view_sets_state_and_redirects(self, mocked_messages):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )
        user = self.get_superuser()

        with self.login_user_context(user):
            response = self.client.post(url)

        # State updated
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.ARCHIVED)
        # State change tracked
        tracking = StateTracking.objects.get()
        self.assertEqual(tracking.version, poll_version_)
        self.assertEqual(tracking.date, now())
        self.assertEqual(tracking.old_state, constants.DRAFT)
        self.assertEqual(tracking.new_state, constants.ARCHIVED)
        self.assertEqual(tracking.user, user)
        # Message displayed
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], "Version archived")
        # Redirect happened
        self.assertRedirectsToVersionList(response, poll_version)

    @patch("django.contrib.messages.add_message")
    def test_archive_view_cannot_be_accessed_for_archived_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.ARCHIVED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToVersionList(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(mocked_messages.call_args[0][2], "Version cannot be archived")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.ARCHIVED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_archive_view_cannot_be_accessed_for_published_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToVersionList(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(mocked_messages.call_args[0][2], "Version cannot be archived")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.PUBLISHED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_archive_view_cannot_be_accessed_for_unpublished_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToVersionList(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(mocked_messages.call_args[0][2], "Version cannot be archived")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.UNPUBLISHED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_archive_view_redirects_when_nonexistent_version(self, mocked_messages):
        url = self.get_admin_url(self.versionable.version_model_proxy, "archive", 89)

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirects(response, "/en/admin/", target_status_code=302)
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], 30)  # warning level

        self.assertEqual(
            mocked_messages.call_args[0][2],
            "poll content version with ID “89” doesn’t exist. Perhaps it was deleted?",
        )

    def test_archive_view_can_be_accessed_by_get_request(self):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "archive", poll_version.pk
        )

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request["REQUEST_METHOD"], "GET")
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.DRAFT)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)


class PublishViewTestCase(BaseStateTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]

    def test_publish_view_doesnt_allow_user_without_staff_permissions(self):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )
        with self.login_user_context(self.get_standard_user()):
            response = self.client.post(url)

        self.assertRedirects(response, admin_reverse("login") + "?next=" + url)
        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.DRAFT)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @freeze_time(None)
    @patch("django.contrib.admin.ModelAdmin.message_user")
    def test_publish_view_sets_state_and_redirects(self, mocked_messages):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )
        user = self.get_superuser()

        with self.login_user_context(user):
            response = self.client.post(url)

        # State updated
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.PUBLISHED)
        # State change tracked
        tracking = StateTracking.objects.get()
        self.assertEqual(tracking.version, poll_version_)
        self.assertEqual(tracking.date, now())
        self.assertEqual(tracking.old_state, constants.DRAFT)
        self.assertEqual(tracking.new_state, constants.PUBLISHED)
        self.assertEqual(tracking.user, user)
        # Message displayed
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], "Version published")
        # Redirect happened
        self.assertRedirectsToPublished(response, poll_version)

    def test_publish_view_redirects_according_to_settings(self):
        from djangocms_versioning import conf

        original_setting = conf.ON_PUBLISH_REDIRECT
        user = self.get_superuser()

        conf.ON_PUBLISH_REDIRECT ="published"
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)
        self.assertRedirectsToPublished(response, poll_version)

        conf.ON_PUBLISH_REDIRECT ="preview"
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)
        self.assertRedirectsToPreview(response, poll_version)

        conf.ON_PUBLISH_REDIRECT ="versions"
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)
        self.assertRedirectsToVersionList(response, poll_version)

        conf.ON_PUBLISH_REDIRECT = original_setting


    def test_publish_resolvable_redirect_url(self):
        from djangocms_versioning import conf

        original_setting = conf.ON_PUBLISH_REDIRECT
        conf.ON_PUBLISH_REDIRECT = "published"

        user = self.get_superuser()
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)

        # when there is no requested redirect
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)

        self.assertEqual(poll_version.content.get_absolute_url(), response.url)

        # when the requested url is resolvable
        resolvable_url = url + "?next=" + helpers.get_preview_url(poll_version.content)

        with self.login_user_context(user):
            response = self.client.post(resolvable_url)

        self.assertEqual(response.url, helpers.get_preview_url(poll_version.content))

        # when the requested url is not resolvable, should default to version list url
        not_resolvable_url = url + "?next=http://example.com"

        with self.login_user_context(user):
            response = self.client.post(not_resolvable_url)

        self.assertEqual(response.url, helpers.get_preview_url(poll_version.content))

        conf.ON_PUBLISH_REDIRECT = original_setting



    def test_published_view_sets_modified_time(self):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )
        user = self.get_superuser()
        with freeze_time("2999-01-11 00:00:00", tz_offset=0), self.login_user_context(
            user
        ):
            self.client.post(url)

        # Refresh object after update
        poll_version.refresh_from_db(fields=["modified"])
        # check modified time is updated as freeze time
        self.assertEqual(
            poll_version.modified,
            datetime.datetime(2999, 1, 11, 00, 00, 00),
        )

    @patch("django.contrib.messages.add_message")
    def test_publish_view_cannot_be_accessed_for_archived_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.ARCHIVED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToPreview(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(mocked_messages.call_args[0][2], "Version cannot be published")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.ARCHIVED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_publish_view_cannot_be_accessed_for_published_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToPreview(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(mocked_messages.call_args[0][2], "Version cannot be published")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.PUBLISHED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_publish_view_cannot_be_accessed_for_unpublished_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToPreview(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(mocked_messages.call_args[0][2], "Version cannot be published")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.UNPUBLISHED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_publish_view_redirects_when_nonexistent_version(self, mocked_messages):
        url = self.get_admin_url(self.versionable.version_model_proxy, "publish", 89)

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirects(response, "/en/admin/", target_status_code=302)
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], 30)  # warning level

        self.assertEqual(
            mocked_messages.call_args[0][2],
            "poll content version with ID “89” doesn’t exist. Perhaps it was deleted?",
        )

    def test_publish_view_cant_be_accessed_by_get_request(self):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 405)

        # Django 2.2 backwards compatibility
        if hasattr(response, "_headers"):
            self.assertEqual(response._headers.get("allow"), ("Allow", "POST"))
        else:
            self.assertEqual(response.headers.get("Allow"), "POST")

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.DRAFT)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)


class UnpublishViewTestCase(BaseStateTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]

    def test_unpublish_view_doesnt_allow_user_without_staff_permissions(self):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )
        with self.login_user_context(self.get_standard_user()):
            response = self.client.post(url)

        self.assertRedirects(response, admin_reverse("login") + "?next=" + url)
        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.PUBLISHED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @freeze_time(None)
    @patch("django.contrib.admin.ModelAdmin.message_user")
    def test_unpublish_view_sets_state_and_redirects(self, mocked_messages):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )
        user = self.get_superuser()

        with self.login_user_context(user):
            response = self.client.post(url)

        # State updated
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.UNPUBLISHED)
        # State change tracked
        tracking = StateTracking.objects.get()
        self.assertEqual(tracking.version, poll_version_)
        self.assertEqual(tracking.date, now())
        self.assertEqual(tracking.old_state, constants.PUBLISHED)
        self.assertEqual(tracking.new_state, constants.UNPUBLISHED)
        self.assertEqual(tracking.user, user)
        # Message displayed
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], "Version unpublished")
        # Redirect happened
        self.assertRedirectsToPreview(response, poll_version)

    def test_unpublish_view_sets_modified_time(self):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )
        user = self.get_superuser()
        with freeze_time("2999-01-11 00:00:00", tz_offset=0), self.login_user_context(
            user
        ):
            self.client.post(url)

        # Refresh object after update
        poll_version.refresh_from_db(fields=["modified"])
        # check modified time is updated as freeze time
        self.assertEqual(
            poll_version.modified,
            datetime.datetime(2999, 1, 11, 00, 00, 00),
        )

    @patch("django.contrib.messages.add_message")
    def test_unpublish_view_cannot_be_accessed_for_archived_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.ARCHIVED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToPreview(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(
            mocked_messages.call_args[0][2], "Version cannot be unpublished"
        )

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.ARCHIVED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_unpublish_view_cannot_be_accessed_for_unpublished_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToPreview(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(
            mocked_messages.call_args[0][2], "Version cannot be unpublished"
        )

        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_unpublish_view_cannot_be_accessed_for_draft_version(self, mocked_messages):
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToPreview(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(
            mocked_messages.call_args[0][2], "Version cannot be unpublished"
        )

        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.DRAFT)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    @patch("django.contrib.messages.add_message")
    def test_unpublish_view_redirects_when_nonexistent_version(self, mocked_messages):
        url = self.get_admin_url(self.versionable.version_model_proxy, "unpublish", 89)

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirects(response, "/en/admin/", target_status_code=302)
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], 30)  # warning level

        self.assertEqual(
            mocked_messages.call_args[0][2],
            "poll content version with ID “89” doesn’t exist. Perhaps it was deleted?",
        )

    def test_unpublish_view_can_be_accessed_by_get_request(self):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request["REQUEST_METHOD"], "GET")
        # status hasn't changed
        poll_version_ = Version.objects.get(pk=poll_version.pk)
        self.assertEqual(poll_version_.state, constants.PUBLISHED)
        # no status change has been tracked
        self.assertEqual(StateTracking.objects.all().count(), 0)

    def test_unpublish_view_uses_setting_to_populate_context(self):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )

        def unpublish_context1(request, version, *args, **kwargs):
            return "Don't unpublish cats. Seriously."

        def unpublish_context2(request, version, *args, **kwargs):
            return "Unpublish the mice instead."

        def publish_context(request, version, *args, **kwargs):
            return (
                "Publish cat pictures only. People aren't interested in anything else."
            )

        versioning_ext = apps.get_app_config("djangocms_versioning").cms_extension
        extra_context_setting = {
            "unpublish": OrderedDict(
                [("cats", unpublish_context1), ("mice", unpublish_context2)]
            ),
            "publish": OrderedDict([("cat_pictures", publish_context)]),
        }

        with patch.object(versioning_ext, "add_to_context", extra_context_setting):
            with self.login_user_context(self.get_superuser()):
                response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("extra_context", response.context.keys())
        expected = OrderedDict(
            [
                ("cats", "Don't unpublish cats. Seriously."),
                ("mice", "Unpublish the mice instead."),
            ]
        )
        self.assertDictEqual(response.context["extra_context"], expected)

        self.assertIn("Don&#x27;t unpublish cats. Seriously.", str(response.content))

        self.assertIn("Unpublish the mice instead.", str(response.content))
        self.assertNotIn("Publish cat pictures only.", str(response.content))

    def test_unpublish_view_doesnt_throw_exception_if_no_app_registered_extra_unpublish_context(
        self
    ):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )
        versioning_ext = apps.get_app_config("djangocms_versioning").cms_extension

        with patch.object(versioning_ext, "add_to_context", {}):
            with self.login_user_context(self.get_superuser()):
                response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

    def test_unpublish_view_redirects_according_to_settings(self):
        from djangocms_versioning import conf

        original_setting = conf.ON_PUBLISH_REDIRECT
        user = self.get_staff_user_with_no_permissions()

        conf.ON_PUBLISH_REDIRECT ="published"
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "unpublish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)
        self.assertRedirectsToPreview(response, poll_version)

        conf.ON_PUBLISH_REDIRECT ="preview"
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)
        self.assertRedirectsToPreview(response, poll_version)

        conf.ON_PUBLISH_REDIRECT ="versions"
        poll_version = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "publish", poll_version.pk
        )

        with self.login_user_context(user):
            response = self.client.post(url)
        self.assertRedirectsToVersionList(response, poll_version)

        conf.ON_PUBLISH_REDIRECT = original_setting


class RevertViewTestCase(BaseStateTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]

    def test_revert_view_sets_modified_time(self):
        poll_version = factories.PollVersionFactory(state=constants.ARCHIVED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "revert", poll_version.pk
        )
        user = self.get_superuser()
        with freeze_time("2999-01-11 00:00:00", tz_offset=0), self.login_user_context(
            user
        ):
            self.client.post(url)

        # get the new reverted draft object
        poll_version_ = Version.objects.filter(state=constants.DRAFT).first()
        # check modified time is updated as freeze time
        self.assertEqual(
            poll_version_.modified,
            datetime.datetime(2999, 1, 11, 00, 00, 00),
        )


class EditRedirectTestCase(BaseStateTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]
        self.superuser = self.get_superuser()

    def test_edit_redirect_view_doesnt_allow_user_without_staff_permissions(self):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", poll_version.pk
        )
        with self.login_user_context(self.get_standard_user()):
            response = self.client.post(url)

        self.assertRedirects(response, admin_reverse("login") + "?next=" + url)
        # no draft was created
        self.assertFalse(Version.objects.filter(state=constants.DRAFT).exists())

    @freeze_time(None)
    def test_edit_redirect_view_creates_draft_and_redirects(self):
        """If the version is published then create a draft and redirect
        to editing it.
        """
        published = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", published.pk
        )
        user = self.get_staff_user_with_no_permissions()
        user.user_permissions.add(self.get_permission("change_pollcontent"))

        with self.login_user_context(user):
            response = self.client.post(url)

        # Draft created
        draft = Version.objects.get(state=constants.DRAFT)
        self.assertEqual(draft.content.poll, published.content.poll)
        self.assertEqual(draft.created_by, user)
        self.assertEqual(draft.created, now())
        # Content copied
        self.assertNotEqual(draft.content.pk, published.content.pk)
        self.assertEqual(draft.content.text, published.content.text)
        self.assertEqual(draft.content.language, published.content.language)
        # Redirect happened
        redirect_url = self.get_admin_url(PollContent, "change", draft.content.pk)
        self.assertRedirects(response, redirect_url, target_status_code=302)

    def test_edit_redirect_view_doesnt_create_draft_if_draft_exists(self):
        """If the version is published, but there is a newer version
        that is a draft then redirect to editing the draft, don't create.
        """
        draft = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", draft.pk
        )
        user = self.get_staff_user_with_no_permissions()
        user.user_permissions.add(self.get_permission("change_pollcontent"))

        with self.login_user_context(user):
            response = self.client.post(url)

        # No drafts created
        self.assertFalse(Version.objects.exclude(pk=draft.pk).exists())
        # Redirect happened
        redirect_url = self.get_admin_url(PollContent, "change", draft.content.pk)
        self.assertRedirects(response, redirect_url, target_status_code=302)

    def test_edit_redirect_view_url_uses_content_id_not_version_id(self):
        """Regression test for a bug. Make sure than when we generate
        the redirect url for the content change page, we use the id
        of the content record, not the id of the version record.
        """
        # All versions are stored in the version table so increase the
        # id of version id sequence by creating a blogpost version
        factories.BlogPostVersionFactory()
        # Now create a poll version - the poll content and version id
        # will be different.
        draft = factories.PollVersionFactory(state=constants.DRAFT)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", draft.pk
        )
        user = self.get_staff_user_with_no_permissions()
        user.user_permissions.add(self.get_permission("change_pollcontent"))

        with self.login_user_context(user):
            response = self.client.post(url)

        # Redirect happened
        redirect_url = self.get_admin_url(PollContent, "change", draft.content.pk)
        self.assertRedirects(response, redirect_url, target_status_code=302)

    @patch("django.contrib.messages.add_message")
    def test_edit_redirect_view_cannot_be_accessed_for_archived_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.ARCHIVED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToVersionList(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(
            mocked_messages.call_args[0][2],
            "Version is not in draft or published state",
        )

        # no draft was created
        self.assertFalse(Version.objects.filter(state=constants.DRAFT).exists())

    @patch("django.contrib.messages.add_message")
    def test_edit_redirect_view_cannot_be_accessed_for_unpublished_version(
        self, mocked_messages
    ):
        poll_version = factories.PollVersionFactory(state=constants.UNPUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertRedirectsToVersionList(response, poll_version)

        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], messages.ERROR)
        self.assertEqual(
            mocked_messages.call_args[0][2],
            "Version is not in draft or published state",
        )

        # no draft was created
        self.assertFalse(Version.objects.filter(state=constants.DRAFT).exists())

    def test_edit_redirect_view_redirects_to_draft_for_published_version_when_draft_exists(
        self
    ):
        published = factories.PollVersionFactory(
            state=constants.PUBLISHED, content__language="en"
        )
        draft = factories.PollVersionFactory(
            state=constants.DRAFT,
            content__poll=published.content.poll,
            content__language="en",
        )
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", published.pk
        )
        user = self.get_staff_user_with_no_permissions()
        user.user_permissions.add(self.get_permission("change_pollcontent"))

        with self.login_user_context(user):
            response = self.client.post(url)

        # redirect happened
        redirect_url = self.get_admin_url(PollContent, "change", draft.content.pk)
        self.assertRedirects(response, redirect_url, target_status_code=302)
        # no draft was created
        self.assertFalse(
            Version.objects.exclude(pk=draft.pk).filter(state=constants.DRAFT).exists()
        )

    def test_edit_redirect_view_editable_object_endpoint(self):
        """
        An editable object should use the correct cms editable endpoint dependant on the
        contents language.

        It is important to use the correct language on the endpoint because any plugins will be
        added by the cms in that language.
        """
        versionable_pagecontent = VersioningCMSConfig.versioning[0]
        # A content object with a default language, be sure to use the languages endpoint
        en_pagecontent = factories.PageVersionFactory(content__language="en")
        en_url = self.get_admin_url(
            versionable_pagecontent.version_model_proxy, "edit_redirect", en_pagecontent.pk
        )
        en_target_url = get_object_edit_url(en_pagecontent.content, language="en")
        # Another content object with a different language, be sure to use the objects language endpoint
        it_pagecontent = factories.PageVersionFactory(content__language="it")
        it_url = self.get_admin_url(
            versionable_pagecontent.version_model_proxy, "edit_redirect", it_pagecontent.pk
        )
        it_target_url = get_object_edit_url(it_pagecontent.content, language="it")

        with self.login_user_context(self.superuser):
            en_response = self.client.post(en_url)
            it_response = self.client.post(it_url)

        self.assertRedirects(en_response, en_target_url, target_status_code=302)
        self.assertRedirects(it_response, it_target_url, target_status_code=302)

    def test_edit_redirect_view_non_editable_object_endpoint(self):
        """
        A non editable object should use the correct internally generated endpoint
        """
        poll_version = factories.PollVersionFactory()
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", poll_version.pk
        )
        target_url = self.get_admin_url(PollContent, "change", poll_version.content.pk)

        with self.login_user_context(self.superuser):
            response = self.client.post(url)

        self.assertRedirects(response, target_url, target_status_code=302)

    def test_edit_redirect_view_preserves_get_params_for_editable_target(self):
        page_versionable = VersioningCMSConfig.versioning[0]
        page_version = factories.PageVersionFactory(content__language="en")
        url = self.get_admin_url(
            page_versionable.version_model_proxy, "edit_redirect", page_version.pk
        )
        params = {"foo": "bar", "next": "/return/"}

        with self.login_user_context(self.superuser):
            response = self.client.post(f"{url}?{urlencode(params)}")

        parsed = urlparse(response.url)
        self.assertEqual(
            parsed.path, get_object_edit_url(page_version.content, language="en")
        )
        self.assertEqual(parse_qs(parsed.query), {"foo": ["bar"], "next": ["/return/"]})

    def test_edit_redirect_view_drops_get_params_for_admin_redirect(self):
        """When the grouper is not managed by a versioning grouper admin,
        force_admin redirects to the content change view and incoming GET
        params are dropped."""
        page_versionable = VersioningCMSConfig.versioning[0]
        draft_version = factories.PageVersionFactory(content__language="en")
        url = self.get_admin_url(
            page_versionable.version_model_proxy, "edit_redirect", draft_version.pk
        )
        params = {"force_admin": "1", "next": "/return/"}

        with self.login_user_context(self.superuser):
            response = self.client.post(f"{url}?{urlencode(params)}")

        parsed = urlparse(response.url)
        self.assertEqual(
            parsed.path,
            self.get_admin_url(
                draft_version.content.__class__, "change", draft_version.content.pk
            ),
        )
        self.assertEqual(parse_qs(parsed.query), {})

    def test_edit_redirect_view_redirects_to_grouper_change_view(self):
        """When the content's grouper is managed by a versioning grouper admin
        (using ``ExtendedGrouperVersionAdminMixin``), force_admin redirects to
        the grouper change view - with the content's grouping fields as query
        params - so both grouper and content fields are visible."""
        published = factories.PollVersionFactory(
            content__language="en", state=constants.PUBLISHED
        )
        poll = published.content.poll
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", published.pk
        )

        with self.login_user_context(self.superuser):
            response = self.client.post(f"{url}?force_admin=1")

        parsed = urlparse(response.url)
        self.assertEqual(parsed.path, self.get_admin_url(Poll, "change", poll.pk))
        self.assertEqual(parse_qs(parsed.query), {"language": ["en"]})

    @patch("django.contrib.messages.add_message")
    def test_edit_redirect_view_handles_nonexistent_version(self, mocked_messages):
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", 89
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.post(url)

        self.assertEqual(response.status_code, 404)
        # no draft was created
        self.assertFalse(Version.objects.filter(state=constants.DRAFT).exists())

    def test_edit_redirect_view_cant_be_accessed_by_get_request(self):
        poll_version = factories.PollVersionFactory(state=constants.PUBLISHED)
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "edit_redirect", poll_version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 405)

        # Django 2.2 backwards compatibility
        if hasattr(response, "_headers"):
            self.assertEqual(response._headers.get("allow"), ("Allow", "POST"))
        else:
            self.assertEqual(response.headers.get("Allow"), "POST")

        # no draft was created
        self.assertFalse(Version.objects.filter(state=constants.DRAFT).exists())


class CompareViewTestCase(CMSTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]
        self.disable_toolbar_params = {
            get_cms_setting("CMS_TOOLBAR_URL__DISABLE"): "1",
            get_cms_setting("CMS_TOOLBAR_URL__PERSIST"): "0",
        }

    def get_staff_user_with_view_permission(self):
        user = self.get_staff_user_with_no_permissions()
        self.add_permission(user, "view_pollcontent")
        return user

    def test_compare_view_doesnt_allow_user_without_staff_permissions(self):
        version = factories.PollVersionFactory()
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "compare", version.pk
        )
        with self.login_user_context(self.get_standard_user()):
            response = self.client.get(url)

        self.assertRedirects(response, admin_reverse("login") + "?next=" + url)

    def test_compare_view_has_version_data_in_context_when_no_get_param(self):
        """When the url for the compare view has no additional params
        version 2 can't be in the context (since we don't know what it
        is yet). So checking we have version 1 and a list of versions
        for the dropdown in context.
        """
        poll = factories.PollFactory()
        versions = factories.PollVersionFactory.create_batch(
            2, content__poll=poll, content__language="en"
        )
        factories.PollVersionFactory(
            content__poll=poll, content__language="fr"
        )  # Same grouper different language
        factories.PollVersionFactory(
            content__language="fr"
        )  # different grouper and different language
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "compare", versions[0].pk
        )
        user = self.get_staff_user_with_view_permission()
        with self.login_user_context(user):
            response = self.client.get(url)
        # the version created last will be in its created state (others might have transitioned to archived)
        self.assertContains(response, versions[1].verbose_name())
        # Get versions[0] from db with the correct state
        version0 = Version.objects.get(pk=versions[0].pk)
        self.assertContains(response, version0.verbose_name())

        context = response.context
        self.assertIn("v1", context)
        self.assertEqual(context["v1"], versions[0])
        self.assertIn("v1_preview_url", context)
        v1_preview_url = helpers.get_preview_url(versions[0].content)
        parsed = urlparse(context["v1_preview_url"])
        self.assertEqual(parsed.path, v1_preview_url)
        self.assertEqual(
            {k: v[0] for k, v in parse_qs(parsed.query).items()},
            self.disable_toolbar_params,
        )
        self.assertNotIn("v2", context)
        self.assertNotIn("v2_preview_url", context)
        self.assertIn("version_list", context)
        self.assertQuerySetEqual(
            context["version_list"],
            [versions[0].pk, versions[1].pk],
            transform=lambda o: o.pk,
            ordered=False,
        )

    def test_compare_view_has_version_data_in_context_when_version2_in_get_param(self):
        """When the url for the compare view does have the compare_to
        GET param we should have all the same params in context as in
        the test above and also version 2.
        """
        poll = factories.PollFactory()
        versions = factories.PollVersionFactory.create_batch(
            3, content__poll=poll, content__language="en"
        )
        # Same grouper and different language
        factories.PollVersionFactory(
            content__poll=poll, content__language="fr"
        )
        # different grouper and different language
        factories.PollVersionFactory(
            content__language="fr"
        )

        url = self.get_admin_url(
            self.versionable.version_model_proxy, "compare", versions[0].pk
        )
        url += f"?compare_to={versions[1].pk}"
        user = self.get_staff_user_with_view_permission()

        with self.login_user_context(user):
            response = self.client.get(url)

        self.assertContains(response, f"Comparing Version #{versions[0].number}")
        self.assertContains(response, f"Version #{versions[0].number}")
        self.assertContains(response, f"Version #{versions[1].number}")

        context = response.context
        self.assertIn("v1", context)
        self.assertEqual(context["v1"], versions[0])
        self.assertIn("v1_preview_url", context)
        v1_preview_url = helpers.get_preview_url(versions[0].content)
        parsed = urlparse(context["v1_preview_url"])
        self.assertEqual(parsed.path, v1_preview_url)
        self.assertEqual(
            {k: v[0] for k, v in parse_qs(parsed.query).items()},
            self.disable_toolbar_params,
        )
        self.assertIn("v2", context)
        self.assertEqual(context["v2"], versions[1])
        self.assertIn("v2_preview_url", context)
        v2_preview_url = helpers.get_preview_url(versions[1].content)
        parsed = urlparse(context["v2_preview_url"])
        self.assertEqual(parsed.path, v2_preview_url)
        self.assertEqual(
            {k: v[0] for k, v in parse_qs(parsed.query).items()},
            self.disable_toolbar_params,
        )
        self.assertIn("version_list", context)
        self.assertQuerySetEqual(
            context["version_list"],
            [versions[0].pk, versions[1].pk, versions[2].pk],
            transform=lambda o: o.pk,
            ordered=False,
        )

    @patch("django.contrib.messages.add_message")
    def test_edit_compare_view_handles_nonexistent_v1(self, mocked_messages):
        url = self.get_admin_url(self.versionable.version_model_proxy, "compare", 89)

        with self.login_user_context(self.get_staff_user_with_view_permission()):
            response = self.client.post(url)

        self.assertRedirects(response, "/en/admin/", target_status_code=302)
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], 30)  # warning level
        self.assertEqual(
            mocked_messages.call_args[0][2],
            "poll content version with ID “89” doesn’t exist. Perhaps it was deleted?",
        )

    @patch("django.contrib.messages.add_message")
    def test_edit_compare_view_handles_nonexistent_v2(self, mocked_messages):
        version = factories.PollVersionFactory()
        url = self.get_admin_url(
            self.versionable.version_model_proxy, "compare", version.pk
        )
        url += "?compare_to=134"

        with self.login_user_context(self.get_staff_user_with_view_permission()):
            response = self.client.post(url)

        self.assertRedirects(response, "/en/admin/", target_status_code=302)
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], 30)  # warning level

        self.assertEqual(
            mocked_messages.call_args[0][2],
            "poll content version with ID “134” doesn’t exist. Perhaps it was deleted?",
        )

    def test_compare_view_denies_staff_user_without_content_permission(self):
        version = factories.PollVersionFactory()
        url = self.get_admin_url(self.versionable.version_model_proxy, "compare", version.pk)

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 403)

    def test_compare_view_allows_staff_user_with_content_change_permission(self):
        version = factories.PollVersionFactory()
        url = self.get_admin_url(self.versionable.version_model_proxy, "compare", version.pk)
        user = self.get_staff_user_with_no_permissions()
        self.add_permission(user, "change_pollcontent")

        with self.login_user_context(user):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

    def test_compare_view_denies_compare_to_version_without_content_permission(self):
        """The version given by compare_to is checked, too."""
        version = factories.PageVersionFactory()
        restricted_version = factories.PageVersionFactory()
        PagePermission.objects.create(
            page=restricted_version.content.page, user=self.get_superuser(), can_view=True, grant_on=ACCESS_PAGE
        )
        url = self.get_admin_url(
            versionables.for_content(PageContent).version_model_proxy, "compare", version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)
            response_compare_to = self.client.get(url + f"?compare_to={restricted_version.pk}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response_compare_to.status_code, 403)

    def test_compare_view_allows_staff_user_for_viewable_page(self):
        """Any staff user may compare versions of a page they can view"""
        version = factories.PageVersionFactory()
        url = self.get_admin_url(
            versionables.for_content(PageContent).version_model_proxy, "compare", version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["v1"], version)

    def test_compare_view_denies_staff_user_for_view_restricted_page(self):
        version = factories.PageVersionFactory()
        other_version = factories.PageVersionFactory(content__page=version.content.page, content__language="en")
        PagePermission.objects.create(
            page=version.content.page, user=self.get_superuser(), can_view=True, grant_on=ACCESS_PAGE
        )
        url = self.get_admin_url(
            versionables.for_content(PageContent).version_model_proxy, "compare", version.pk
        )

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)
            response_compare_to = self.client.get(url + f"?compare_to={other_version.pk}")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response_compare_to.status_code, 403)



class VersionChangeListViewTestCase(CMSTestCase):
    def setUp(self):
        self.superuser = self.get_superuser()
        self.versionable = PollsCMSConfig.versioning[0]

    def test_no_querystring_shows_form(self):
        """Test that going to a changelist with no data in querystring
        shows a form to select a grouper.
        """
        pv = factories.PollVersionFactory()

        with self.login_user_context(self.superuser):
            response = self.client.get(
                self.get_admin_url(self.versionable.version_model_proxy, "changelist"),
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("form", response.context)
        self.assertIn("poll", response.context["form"].fields)
        self.assertIn(
            (pv.content.poll.pk, str(pv.content.poll)),
            response.context["form"].fields["poll"].choices,
        )

    def test_missing_grouper(self):
        """Test that going to a changelist with no grouper in querystring
        shows an error.
        """
        with self.login_user_context(self.superuser):
            response = self.client.get(
                self.get_admin_url(self.versionable.version_model_proxy, "changelist")
                + "?foo=1",
                follow=True,
            )

        self.assertRedirects(
            response, "/en/admin/djangocms_versioning/pollcontentversion/?e=1"
        )

    def test_missing_grouper_does_not_exist(self):
        """Go to changelist with a grouper that does not exist in querystring
        returns the status code 404. The grouper does not exist.
        """
        self.client.force_login(self.superuser)
        response = self.client.get(
            self.get_admin_url(self.versionable.version_model_proxy, "changelist")
            + "?poll=999",
            follow=True,
        )

        self.assertEqual(response.status_code, 404)

    def test_grouper_filtering(self):
        pv = factories.PollVersionFactory()
        factories.PollVersionFactory.create_batch(4)

        with self.login_user_context(self.superuser):
            querystring = f"?poll={pv.content.poll_id}"
            response = self.client.get(
                self.get_admin_url(self.versionable.version_model_proxy, "changelist")
                + querystring
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("cl", response.context)
        self.assertQuerySetEqual(
            response.context["cl"].queryset,
            [pv.pk],
            transform=lambda x: x.pk,
            ordered=False,
        )

    def test_view_language_on_poll_with_no_language_content(self):
        """A multi lingual model shows an empty version list when no
        language filters / additional grouping values exist for the grouper
        """
        changelist_url = self.get_admin_url(self.versionable.version_model_proxy, "changelist")
        version = factories.PollVersionFactory(content__language="en")

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(changelist_url, {"language": "fr", "poll": version.content.poll_id})

        self.assertEqual(200, response.status_code)
        self.assertEqual(0, response.context["cl"].queryset.count())

    def test_view_language_on_polls_with_language_content(self):
        """A multi lingual model shows the correct values when
        language filters / additional grouping values are set
        """
        changelist_url = self.get_admin_url(self.versionable.version_model_proxy, "changelist")
        poll = factories.PollFactory()
        en_version1 = factories.PollVersionFactory(content__poll=poll, content__language="en")
        fr_version1 = factories.PollVersionFactory(content__poll=poll, content__language="fr")

        with self.login_user_context(self.get_superuser()):
            fr_response = self.client.get(changelist_url, {"language": "fr", "poll": poll.pk})
            en_response = self.client.get(changelist_url, {"language": "en", "poll": poll.pk})

        # English values checked
        self.assertEqual(200, en_response.status_code)
        self.assertEqual(1, en_response.context["cl"].queryset.count())
        self.assertEqual(en_version1.content, en_response.context["cl"].queryset.first().content)
        # French values checked
        self.assertEqual(200, fr_response.status_code)
        self.assertEqual(1, fr_response.context["cl"].queryset.count())
        self.assertEqual(fr_version1.content, fr_response.context["cl"].queryset.first().content)

    def test_changelist_view_displays_correct_breadcrumbs(self):
        from django import VERSION as DJANGO_VERSION

        poll_content = factories.PollContentWithVersionFactory()
        url = self.get_admin_url(self.versionable.version_model_proxy, "changelist")
        url += "?poll=" + str(poll_content.poll_id)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        # Traverse the returned html to find the breadcrumbs
        soup = BeautifulSoup(str(response.content), features="lxml")
        if DJANGO_VERSION >= (6, 1):
            breadcrumb_html = soup.find("ol", class_="breadcrumbs")
            expected = """<ol class="breadcrumbs">\\n    <li><a href="/en/admin/">Home</a></li>\\n"""
            expected += """    <li><a href="/en/admin/polls/">Polls</a></li>\\n"""
            expected += """    <li><a href="/en/admin/polls/pollcontent/">Poll contents</a></li>\\n"""
            expected += f"""    <li><a href="/en/admin/polls/pollcontent/{poll_content.pk}/change/">"""
            expected += f"""{str(poll_content)}</a></li>\\n"""
            expected += """    <li aria-current="page">Versions</li>\\n</ol>"""
        else:
            breadcrumb_html = soup.find("div", class_="breadcrumbs")
            expected = """<div class="breadcrumbs">\\n<a href="/en/admin/">Home</a>\\n› """
            expected += """<a href="/en/admin/polls/">Polls</a>\\n› """
            expected += """<a href="/en/admin/polls/pollcontent/">Poll contents</a>\\n› """
            expected += f"""<a href="/en/admin/polls/pollcontent/{poll_content.pk}/change/">"""
            expected += f"""{str(poll_content)}</a>\\n› """
            expected += """Versions\\n</div>"""
        # Assert the breadcrumbs
        self.assertEqual(str(breadcrumb_html), expected)

    def test_changelist_view_displays_correct_breadcrumbs_when_app_defines_breadcrumbs(
        self
    ):

        # The blogpost test app defines a breadcrumb template in
        # templates/admin/djangocms_versioning/blogpost/blogcontent/versioning_breadcrumbs.html
        # This test checks that template gets used.
        blog_content = factories.BlogContentWithVersionFactory()
        versionable = BlogpostCMSConfig.versioning[0]
        url = self.get_admin_url(versionable.version_model_proxy, "changelist")
        url += "?blogpost=" + str(blog_content.blogpost_id)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)
        # Assert the breadcrumbs
        expected = """<div class="breadcrumbs">Blog post breadcrumbs bla bla</div>"""
        self.assertContains(response, expected)

    def test_changelist_view_displays_correct_breadcrumbs_for_extra_grouping_values(
        self
    ):
        from django import VERSION as DJANGO_VERSION

        with freeze_time("1999-09-09"):
            # Make sure the English version is older than the French
            # So that the French one is in fact the latest one
            page_content_en = factories.PageContentWithVersionFactory(language="en")
        factories.PageContentWithVersionFactory(
            language="fr", page=page_content_en.page
        )
        versionable = VersioningCMSConfig.versioning[0]
        url = self.get_admin_url(versionable.version_model_proxy, "changelist")
        # Specify English here - this should mean the version picked up
        # for the breadcrumbs is the English one, not the French one
        url += f"?page={str(page_content_en.page_id)}&language=en"

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        # Traverse the returned html to find the breadcrumbs
        soup = BeautifulSoup(str(response.content), features="lxml")
        # Assert the breadcrumbs - we should have ignored the French one
        # and put the English one in the breadcrumbs
        pk = page_content_en.pk
        if DJANGO_VERSION >= (6, 1):
            breadcrumb_html = soup.find("ol", class_="breadcrumbs")
            expected = """<ol class="breadcrumbs">\\n    <li><a href="/en/admin/">Home</a></li>\\n"""
            expected += """    <li><a href="/en/admin/cms/">django CMS</a></li>\\n"""
            expected += """    <li><a href="/en/admin/cms/pagecontent/">Page contents</a></li>\\n"""
            expected += f"""    <li><a href="/en/admin/cms/pagecontent/{pk}/change/">{page_content_en}</a></li>\\n"""
            expected += """    <li aria-current="page">Versions</li>\\n</ol>"""
        else:
            breadcrumb_html = soup.find("div", class_="breadcrumbs")
            expected = """<div class="breadcrumbs">\\n<a href="/en/admin/">Home</a>\\n› """
            expected += """<a href="/en/admin/cms/">django CMS</a>\\n› """
            expected += """<a href="/en/admin/cms/pagecontent/">Page contents</a>\\n› """
            expected += f"""<a href="/en/admin/cms/pagecontent/{pk}/change/">{page_content_en}</a>\\n› """
            expected += """Versions\\n</div>"""

        self.assertEqual(str(breadcrumb_html), expected)

    def test_changelist_view_redirects_on_url_params_that_arent_grouping_params(self):
        # NOTE: Not sure this is really how the changelist should behave
        # but need a smoketest that it is not throwing errors it definitely shouldn't
        page_content = factories.PageContentWithVersionFactory()
        versionable = VersioningCMSConfig.versioning[0]
        url = self.get_admin_url(versionable.version_model_proxy, "changelist")
        url += f"?title={page_content.title}&page={str(page_content.page_id)}"

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        expected_redirect = self.get_admin_url(
            versionable.version_model_proxy, "changelist"
        )
        expected_redirect += "?e=1"
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, expected_redirect)

    def test_changelist_view_redirects_on_url_params_that_dont_exist(self):
        # NOTE: Not sure this is really how the changelist should behave
        # but need a smoketest that it is not throwing errors it definitely shouldn't
        page_content = factories.PageContentWithVersionFactory()
        versionable = VersioningCMSConfig.versioning[0]
        url = self.get_admin_url(versionable.version_model_proxy, "changelist")
        url += "?crocodiles=true&page=" + str(page_content.page_id)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        expected_redirect = self.get_admin_url(
            versionable.version_model_proxy, "changelist"
        )
        expected_redirect += "?e=1"
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, expected_redirect)

    def test_changelist_view_requires_change_permission(self):
        user = self.get_staff_user_with_no_permissions()
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="djangocms_versioning",
                codename="change_pagecontentversion",
            )
        )
        page_content = factories.PageContentWithVersionFactory()
        versionable = VersioningCMSConfig.versioning[0]
        url = self.get_admin_url(versionable.version_model_proxy, "changelist")
        url += "?page=" + str(page_content.page_id)

        with self.login_user_context(user):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

    def test_changelist_view_user_doesnt_have_permission(self):
        page_content = factories.PageContentWithVersionFactory()
        versionable = VersioningCMSConfig.versioning[0]
        url = self.get_admin_url(versionable.version_model_proxy, "changelist")
        url += "?page=" + str(page_content.page_id)

        with self.login_user_context(self.get_staff_user_with_no_permissions()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 403)


class VersionChangeViewTestCase(CMSTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]
        self.superuser = self.get_superuser()

    def test_change_view_returns_200_for_draft(self):
        content = factories.PollContentWithVersionFactory(
            version__state=constants.DRAFT
        )
        url = self.get_admin_url(PollContent, "change", content.pk)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

    def test_change_view_returns_readonly_for_published(self):
        content = factories.PollContentWithVersionFactory(
            version__state=constants.PUBLISHED
        )
        url = self.get_admin_url(PollContent, "change", content.pk)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(flatten_fieldsets(response.context["adminform"].fieldsets)),
            set(response.context["adminform"].readonly_fields),
        )

    def test_change_view_returns_readonly_for_unpublished(self):
        content = factories.PollContentWithVersionFactory(
            version__state=constants.UNPUBLISHED
        )
        url = self.get_admin_url(PollContent, "change", content.pk)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(flatten_fieldsets(response.context["adminform"].fieldsets)),
            set(response.context["adminform"].readonly_fields),
        )

    def test_change_view_returns_readonly_for_archived(self):
        content = factories.PollContentWithVersionFactory(
            version__state=constants.ARCHIVED
        )
        url = self.get_admin_url(PollContent, "change", content.pk)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(flatten_fieldsets(response.context["adminform"].fieldsets)),
            set(response.context["adminform"].readonly_fields),
        )

    @patch("django.contrib.messages.add_message")
    def test_change_view_redirects_for_nonexistent_object(self, mocked_messages):
        url = self.get_admin_url(PollContent, "change", 144)

        with self.login_user_context(self.superuser):
            response = self.client.get(url)

        self.assertRedirects(response, "/en/admin/", target_status_code=302)
        self.assertEqual(mocked_messages.call_count, 1)
        self.assertEqual(mocked_messages.call_args[0][1], 30)  # warning level
        self.assertEqual(
            mocked_messages.call_args[0][2],
            "poll content with ID “144” doesn’t exist. Perhaps it was deleted?",
        )

    def test_change_view_action_compare_versions_one_selected(self):
        """
        A validation message is shown when one versioning option is selected
        to compare
        """
        poll = factories.PollFactory()
        factories.PollVersionFactory.create_batch(4, content__poll=poll)
        querystring = f"?poll={poll.pk}"
        endpoint = (
            self.get_admin_url(self.versionable.version_model_proxy, "changelist")
            + querystring
        )

        with self.login_user_context(self.superuser):
            data = {
                "action": "compare_versions",
                ACTION_CHECKBOX_NAME: ["2"],
                "post": "yes",
            }
            response = self.client.post(endpoint, data, follow=True)

        self.assertContains(response, "Exactly two versions need to be selected.")

    def test_change_view_action_compare_versions_two_selected(self):
        """
        The user is redirectd to the compare view with two versions selected
        """
        poll = factories.PollFactory()
        versions = factories.PollVersionFactory.create_batch(4, content__poll=poll)
        querystring = f"?poll={poll.pk}"
        endpoint = (
            self.get_admin_url(self.versionable.version_model_proxy, "changelist")
            + querystring
        )
        success_redirect = self.get_admin_url(
            self.versionable.version_model_proxy, "compare", versions[0].pk
        )
        success_redirect += f"?compare_to={versions[1].pk}"
        with self.login_user_context(self.superuser):
            data = {
                "action": "compare_versions",
                ACTION_CHECKBOX_NAME: [versions[0].pk, versions[1].pk],
                "post": "yes",
            }
            response = self.client.post(endpoint, data, follow=True)

        self.assertNotContains(response, "Two versions have to be selected.")
        self.assertRedirects(response, success_redirect, status_code=302)

    def test_change_view_action_compare_versions_three_selected(self):
        """
        A validation message is shown when three versioning options are selected
        to compare
        """
        poll = factories.PollFactory()
        factories.PollVersionFactory.create_batch(4, content__poll=poll)
        querystring = f"?poll={poll.pk}"
        endpoint = (
            self.get_admin_url(self.versionable.version_model_proxy, "changelist")
            + querystring
        )

        with self.login_user_context(self.superuser):
            data = {
                "action": "compare_versions",
                ACTION_CHECKBOX_NAME: ["1", "2", "3"],
                "post": "yes",
            }
            response = self.client.post(endpoint, data, follow=True)

        self.assertContains(response, "Exactly two versions need to be selected.")


class VersionBulkDeleteViewTestCase(CMSTestCase):
    def setUp(self):
        self.versionable = PollsCMSConfig.versioning[0]
        self.superuser = self.get_superuser()

    @patch("djangocms_versioning.conf.ALLOW_DELETING_VERSIONS", True)
    def test_change_view_action_bulk_delete_versions_three_selected(self):
        """
        Query returns 1 versions when three versioning options are selected
        to delete
        """
        poll = factories.PollFactory()
        versions = factories.PollVersionFactory.create_batch(4, content__poll=poll, state=constants.ARCHIVED)
        querystring = f"?poll={poll.pk}"
        endpoint = (
            self.get_admin_url(self.versionable.version_model_proxy, "changelist")
            + querystring
        )

        with self.login_user_context(self.superuser):
            data = {
                "action": "delete_selected",
                ACTION_CHECKBOX_NAME: [str(version.pk) for version in versions[1:]],
                "post": "yes",
            }
            response = self.client.post(endpoint, data, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(PollContent._base_manager.all().count(), 1)


    @patch("djangocms_versioning.conf.ALLOW_DELETING_VERSIONS", True)
    def test_change_view_action_bulk_delete_versions_gives_warning_when_published_selected(self):
        """
        Nothing is deleted if a published (or draft) version is amongst the selected objects
        """
        poll = factories.PollFactory()
        published = factories.PollVersionFactory(state=constants.PUBLISHED)
        versions = factories.PollVersionFactory.create_batch(4, content__poll=poll)
        querystring = f"?poll={poll.pk}"
        endpoint = (
            self.get_admin_url(self.versionable.version_model_proxy, "changelist")
            + querystring
        )

        with self.login_user_context(self.superuser):
            data = {
                "action": "delete_selected",
                ACTION_CHECKBOX_NAME: [published.pk] + [version.pk for version in versions],
                "post": "yes",
            }
            response = self.client.post(endpoint, data, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(PollContent._base_manager.all().count(), 1 + 4)

    @patch("djangocms_versioning.conf.ALLOW_DELETING_VERSIONS", True)
    def test_bulk_delete_action_confirmation(self):
        version = factories.PollVersionFactory(state=constants.ARCHIVED)
        url = self.get_admin_url(self.versionable.version_model_proxy, "changelist")
        url += f"?poll={version.content.poll.pk}"
        data = {
            "action": "delete_selected",
            ACTION_CHECKBOX_NAME: [version.pk],
        }
        with self.login_user_context(self.superuser):
            response = self.client.post(url, data, follow=True)

        # Check that the confirmation page is displayed
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Are you sure you want to delete the selected poll content version?")
        # Check that the poll content is contained in the confirmation
        self.assertContains(response, str(version))


class ExtendedVersionAdminTestCase(CMSTestCase):

    def test_extended_version_change_list_display_renders_from_provided_list_display(self):
        """
        All fields are present for a content object if the class inheriting the mixin:
        ExtendedVersionAdminMixin has set any fields to display.
        This will be the list of fields the user has added and the fields & actions set by the mixin.
        """
        content = factories.PollContentFactory(language="en")
        factories.PollVersionFactory(content=content)

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(PollContent, "changelist"))

        # Check response is valid
        self.assertEqual(200, response.status_code)

        # Check list_display item is rendered
        self.assertContains(
            response,
            f'<a href="/en/admin/polls/pollcontent/{content.id}/change/">[TEST]{content.text}</a>'
        )
        # Check list_action links are rendered
        self.assertContains(response, "cms-action-btn")
        self.assertContains(response, "cms-action-preview")
        self.assertContains(response, "cms-action-edit")
        self.assertContains(response, "cms-action-manage-versions")
        self.assertContains(response, "js-action")

    def test_extended_version_change_list_display_renders_without_list_display(self):
        """
        A default is set for the content object if the class inheriting the mixin:
        ExtendedVersionAdminMixin has not set any list_display fields.
        """
        factories.BlogContentWithVersionFactory()

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(BlogContent, "changelist"))

        # Check response is valid
        self.assertEqual(200, response.status_code)
        # Check for default value
        self.assertContains(response, 'class="field-__str__"')
        # Check list_action links are rendered
        self.assertContains(response, "cms-action-btn")
        self.assertContains(response, "cms-action-preview")
        self.assertContains(response, "cms-action-edit")
        self.assertContains(response, "cms-action-manage-versions")
        self.assertContains(response, "js-action")

    def test_extended_version_get_list_display_with_field_modifier_cms_config(self):
        """
        With extended_admin_field_modifiers configured, the list_display swaps the field provided, with the method
        provided
        """
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[PollContent]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()

        list_display = modeladmin.get_list_display(request)

        self.assertTrue(callable(list_display[0]))

    def test_extended_version_get_list_display_without_field_modifier_cms_config(self):
        """
        Without extended_admin_field_modifiers, no change to the list_display is required
        """
        factories.BlogContentWithVersionFactory()
        modeladmin = admin.site._registry[BlogContent]
        request = self.get_request("/")
        request.user = self.get_superuser()

        list_display = modeladmin.get_list_display(request)

        self.assertEqual("__str__", list_display[0])

    def test_extended_version_extend_list_display(self):
        """
        With a valid config the target field should be replaced with the field modifier method
        """
        def field_modifier(obj, field):
            return obj.getattr(field)
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[PollContent]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"text": field_modifier}
        list_display = ("text", )

        list_display = modeladmin.extend_list_display(request, modifier_dict, list_display)

        self.assertTrue(callable(list_display[0]))

    def test_extended_version_extend_list_display_handles_non_callable(self):
        """
        When a non-callable is provided as the field modifier method, ImproperlyConfigured is raised
        """
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[PollContent]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"text": "field_modifier"}
        list_display = ("text", )

        with self.assertRaises(ImproperlyConfigured):
            modeladmin.extend_list_display(request, modifier_dict, list_display)

    def test_get_field_modifier(self):
        """
        Get field modifier returns modified field from returned inner method
        """
        def field_modifier(obj, field):
            return getattr(obj, field) + " Test!"
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[PollContent]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"text": field_modifier}

        modified_field = modeladmin._get_field_modifier(request, modifier_dict, "text")

        self.assertEqual("{} {}".format(content.text, "Test!"), modified_field(content))

    def test_extended_version_extend_list_display_handles_non_existent_field(self):
        """
        When a non-existent field is provided as the target, ImproperlyConfigured is raised
        """
        def field_modifier(obj, field):
            return obj.getattr(field)
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[PollContent]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"non_existent": field_modifier}
        list_display = ("text", )

        with self.assertRaises(ImproperlyConfigured):
            modeladmin.extend_list_display(request, modifier_dict, list_display)

    def test_extended_version_get_list_display_incorrectly_configured(self):
        """
        With an incorrect configuration provided, the admin should raise the appropriate error
        """
        factories.IncorrectBlogContentWithVersionFactory()
        modeladmin = admin.site._registry[IncorrectBlogContent]
        request = self.get_request("/")
        request.user = self.get_superuser()

        with self.assertRaises(ImproperlyConfigured):
            modeladmin.get_list_display(request)

    def test_extended_version_change_list_author_ordering(self):
        """
        The author is sortable by username in both ascending and descending order
        """
        # Create a series of users, so we can order them alphabetically by username!
        user_first = factories.UserFactory(username="A Username Capitalised")
        user_first_lower = factories.UserFactory(username="a username lower")
        user_middle = factories.UserFactory(username="Middle Username Capitalised")
        user_middle_lower = factories.UserFactory(username="middle username lower")
        user_last = factories.UserFactory(username="Z Username Capitalised")
        user_last_lower = factories.UserFactory(username="z username lower")
        # Create some pollcontent and their corresponding versions, and polls!
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_first,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_first_lower,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_middle,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_middle_lower,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_last,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_last_lower,
        )
        request = RequestFactory().get("/", IS_POPUP_VAR=1)
        request.user = self.get_superuser()
        modeladmin = admin.site._registry[PollContent]
        # List display must be accessed via the changelist, as the list may be incomplete when accessed from admin
        admin_field_list = modeladmin.get_changelist_instance(request).list_display
        author_index = admin_field_list.index("get_author")

        with self.login_user_context(self.get_superuser()):
            base_url = self.get_admin_url(PollContent, "changelist")
            base_url += f"?o={author_index}"
            response = self.client.get(base_url)
        soup = BeautifulSoup(response.content, "html.parser")
        results = soup.find_all("td", class_="field-get_author")

        self.assertEqual(results[0].text, user_first.username)
        self.assertEqual(results[1].text, user_first_lower.username)
        self.assertEqual(results[2].text, user_middle.username)
        self.assertEqual(results[3].text, user_middle_lower.username)
        self.assertEqual(results[4].text, user_last.username)
        self.assertEqual(results[5].text, user_last_lower.username)

        with self.login_user_context(self.get_superuser()):
            base_url = self.get_admin_url(PollContent, "changelist")
            base_url += f"?o={-abs(author_index)}"
            response = self.client.get(base_url)
        soup = BeautifulSoup(response.content, "html.parser")
        results = soup.find_all("td", class_="field-get_author")

        self.assertEqual(results[5].text, user_first.username)
        self.assertEqual(results[4].text, user_first_lower.username)
        self.assertEqual(results[3].text, user_middle.username)
        self.assertEqual(results[2].text, user_middle_lower.username)
        self.assertEqual(results[1].text, user_last.username)
        self.assertEqual(results[0].text, user_last_lower.username)


class ExtendedVersionGrouperAdminTestCase(CMSTestCase):

    def test_extended_grouper_change_list_display_renders_from_provided_list_display(self):
        """
        All fields are present for a grouper object if the class inheriting the mixin:
        ExtendedGrouperVersionAdminMixin has set any fields to display.
        This will be the list of fields the user has added and the fields & actions set by the mixin.
        """
        content = factories.PollContentFactory(language="en")
        factories.PollVersionFactory(content=content)

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(Poll, "changelist"))

        # Check response is valid
        self.assertEqual(200, response.status_code)
        # Check list_display item is rendered
        self.assertContains(
            response,
            f'<a href="/en/admin/polls/poll/{content.poll.id}/change/">[TEST]{content.text}</a>',
        )
        # Check list_action links are rendered
        self.assertContains(response, "cms-action-btn")
        if cms_version < "5.1":
            # Before django CMS 5.1, preview action was added
            self.assertContains(response, "cms-action-view")
        else:
            # Since django CMS 5.1, edit actions are added but only if the model is frontend-editable
            # Poll is not, and does not add the action itself.
            self.assertNotContains(response, "cms-action-view")
        self.assertContains(response, "cms-action-settings")
        self.assertContains(response, "js-action")

    def xx_test_extended_version_change_list_display_renders_without_list_display(self):  # N/A
        """
        A default is set for the content object if the class inheriting the mixin:
        ExtendedVersionAdminMixin has not set any list_display fields.
        """
        factories.BlogContentWithVersionFactory()

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(BlogContent, "changelist"))

        # Check response is valid
        self.assertEqual(200, response.status_code)
        # Check for default value
        self.assertContains(response, 'class="field-__str__"')
        # Check list_action links are rendered
        self.assertContains(response, "cms-action-btn")
        self.assertContains(response, "cms-action-view")
        self.assertContains(response, "cms-action-settings")
        self.assertContains(response, "js-action")

    def test_extended_grouper_get_list_display_with_field_modifier_cms_config(self):
        """
        With extended_admin_field_modifiers configured, the list_display swaps the field provided, with the method
        provided
        """
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[Poll]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()

        list_display = modeladmin.get_list_display(request)
        self.assertTrue(callable(list_display[0]))

    def test_extended_grouper_get_list_display_without_field_modifier_cms_config(self):
        """
        Without extended_admin_field_modifiers, no change to the list_display is required
        """
        factories.BlogContentWithVersionFactory()
        modeladmin = admin.site._registry[BlogPost]
        request = self.get_request("/")
        request.user = self.get_superuser()

        list_display = modeladmin.get_list_display(request)

        self.assertEqual("__str__", list_display[0])

    def test_extended_grouper_extend_list_display(self):
        """
        With a valid config the target field should be replaced with the field modifier method
        """
        def field_modifier(obj, field):
            return obj.getattr(field)
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[Poll]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"text": field_modifier}
        list_display = ("content__text", )

        list_display = modeladmin.extend_list_display(request, modifier_dict, list_display)

        self.assertTrue(callable(list_display[0]))

    def test_extended_grouper_extend_list_display_handles_non_callable(self):
        """
        When a non-callable is provided as the field modifier method, ImproperlyConfigured is raised
        """
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[Poll]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"text": "field_modifier"}
        list_display = ("content__text", )

        with self.assertRaises(ImproperlyConfigured):
            modeladmin.extend_list_display(request, modifier_dict, list_display)

    def test_grouper_get_field_modifier(self):
        """
        Get field modifier returns modified field from returned inner method
        """
        def field_modifier(obj, field):
            return getattr(obj, field) + " Test!"
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[Poll]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"text": field_modifier}

        modified_field = modeladmin._get_field_modifier(request, modifier_dict, "text")

        self.assertEqual("{} {}".format(content.text, "Test!"), modified_field(content))

    def test_extended_grouper_extend_list_display_handles_non_existent_field(self):
        """
        When a non-existent field is provided as the target, ImproperlyConfigured is raised
        """
        def field_modifier(obj, field):
            return obj.getattr(field)
        content = factories.PollContentFactory(language="en")
        modeladmin = admin.site._registry[Poll]
        factories.PollVersionFactory(content=content)
        request = self.get_request("/")
        request.user = self.get_superuser()
        modifier_dict = {"non_existent": field_modifier}
        list_display = ("content__text", )

        with self.assertRaises(ImproperlyConfigured):
            modeladmin.extend_list_display(request, modifier_dict, list_display)

    def test_extended_grouper_change_list_author_ordering(self):
        """
        The author is sortable by username in both ascending and descending order
        """
        # Create a series of users, so we can order them alphabetically by username!
        user_first = factories.UserFactory(username="A Username Capitalised")
        user_first_lower = factories.UserFactory(username="a username lower")
        user_middle = factories.UserFactory(username="Middle Username Capitalised")
        user_middle_lower = factories.UserFactory(username="middle username lower")
        user_last = factories.UserFactory(username="Z Username Capitalised")
        user_last_lower = factories.UserFactory(username="z username lower")
        # Create some pollcontent and their corresponding versions, and polls!
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_first,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_first_lower,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_middle,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_middle_lower,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_last,
        )
        factories.PollVersionFactory(
            content=factories.PollContentFactory(language="en"),
            created_by=user_last_lower,
        )
        request = RequestFactory().get("/", IS_POPUP_VAR=1)
        request.user = self.get_superuser()
        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        # List display must be accessed via the changelist, as the list may be incomplete when accessed from admin
        admin_field_list = modeladmin.get_changelist_instance(request).list_display
        author_index = admin_field_list.index("get_author")

        with self.login_user_context(self.get_superuser()):
            base_url = self.get_admin_url(Poll, "changelist")
            base_url += f"?o={author_index}"
            response = self.client.get(base_url)
        soup = BeautifulSoup(response.content, "html.parser")
        results = soup.find_all("td", class_="field-get_author")

        self.assertEqual(results[0].text, user_first.username)
        self.assertEqual(results[1].text, user_first_lower.username)
        self.assertEqual(results[2].text, user_middle.username)
        self.assertEqual(results[3].text, user_middle_lower.username)
        self.assertEqual(results[4].text, user_last.username)
        self.assertEqual(results[5].text, user_last_lower.username)

        with self.login_user_context(self.get_superuser()):
            base_url = self.get_admin_url(Poll, "changelist")
            base_url += f"?o={-abs(author_index)}"
            response = self.client.get(base_url)
        soup = BeautifulSoup(response.content, "html.parser")
        results = soup.find_all("td", class_="field-get_author")

        self.assertEqual(results[5].text, user_first.username)
        self.assertEqual(results[4].text, user_first_lower.username)
        self.assertEqual(results[3].text, user_middle.username)
        self.assertEqual(results[2].text, user_middle_lower.username)
        self.assertEqual(results[1].text, user_last.username)
        self.assertEqual(results[0].text, user_last_lower.username)


class DefaultGrouperAdminTestCase(CMSTestCase):

    def test_get_list_display(self):
        """
        The default grouper admin should return the default list display
        """

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request("/")
        request.user = self.get_superuser()

        list_display = modeladmin.get_list_display(request)
        list_display_functions = [fn.__name__ for fn in list_display if callable(fn)]

        self.assertIn("indicator", list_display_functions)
        self.assertIn("list_actions", list_display_functions)

    def test_can_change_content(self):
        """
        The default grouper admin should allow changing content
        """
        from djangocms_versioning.admin import ExtendedGrouperVersionAdminMixin

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request("/")
        request.user = self.get_superuser()

        draft_version = factories.PollVersionFactory(content__language="en")
        public_version = factories.PollVersionFactory(content__language="en", state=constants.PUBLISHED)

        self.assertIsInstance(modeladmin, ExtendedGrouperVersionAdminMixin)
        can_change = modeladmin.can_change_content(request, None)
        self.assertTrue(can_change)
        can_change = modeladmin.can_change_content(request, draft_version.content)
        self.assertTrue(can_change)
        can_change = modeladmin.can_change_content(request, public_version.content)
        self.assertFalse(can_change)

    def test_changelist_with_content_without_version(self):
        """Content objects without a version (e.g. created before versioning was enabled)
        must neither be prefetched nor break the changelist. See #602."""
        version = factories.PollVersionFactory(content__language="en")
        poll = version.content.poll
        # Content object of the same grouper which has no version
        versionless_content = factories.PollContentFactory(poll=poll, language="en")

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request("/")
        request.user = self.get_superuser()

        obj = modeladmin.get_queryset(request).get(pk=poll.pk)

        self.assertNotIn(versionless_content, obj._prefetched_contents)
        self.assertEqual(modeladmin.get_content_obj(obj), version.content)

        indicator = modeladmin.get_indicator_column(request)
        self.assertIn("cms-pagetree-node-state-draft", indicator(obj))

    def test_changelist_indicator_with_only_content_without_version(self):
        """A grouper whose only content object has no version renders an empty
        indicator instead of raising. See #602."""
        poll = factories.PollFactory()
        factories.PollContentFactory(poll=poll, language="en")

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request("/")
        request.user = self.get_superuser()

        obj = modeladmin.get_queryset(request).get(pk=poll.pk)

        self.assertEqual(obj._prefetched_contents, [])
        self.assertIsNone(modeladmin.get_content_obj(obj))

        indicator = modeladmin.get_indicator_column(request)
        self.assertIn("cms-pagetree-node-state-empty", indicator(obj))

    def test_prepopulated_fields_excluded_when_readonly(self):
        """Prepopulated fields referencing readonly content fields must be
        excluded to avoid a KeyError in Django's AdminForm. See #532."""
        from cms.admin.utils import CONTENT_PREFIX

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request("/")
        request.user = self.get_superuser()

        # Simulate prepopulated_fields on the admin class
        original = modeladmin.__class__.prepopulated_fields
        modeladmin.__class__.prepopulated_fields = {
            CONTENT_PREFIX + "text": [CONTENT_PREFIX + "language"],
        }
        try:
            # Draft version: content is editable, prepopulated_fields should be kept
            draft_version = factories.PollVersionFactory(content__language="en")
            prepopulated = modeladmin.get_prepopulated_fields(
                request, draft_version.content.poll
            )
            self.assertIn(CONTENT_PREFIX + "text", prepopulated)

            # Published version: content is readonly, prepopulated_fields should be removed
            public_version = factories.PollVersionFactory(content__language="en", state=constants.PUBLISHED)
            prepopulated = modeladmin.get_prepopulated_fields(
                request, public_version.content.poll
            )
            self.assertNotIn(CONTENT_PREFIX + "text", prepopulated)
        finally:
            modeladmin.__class__.prepopulated_fields = original

    @skipUnless(CMS_SUPPORTS_CONTENT_PK_URL_PARAM, "django-cms < 5.1 cannot request a content object by pk")
    def test_get_content_obj_honours_requested_content_pk(self):
        """A content object requested by primary key must win over the prefetch cache.

        ``ExtendedGrouperVersionAdminMixin.get_queryset`` always prefetches the latest
        content, so reading that cache unconditionally would make the grouper admin's
        ``content_pk_url_param`` a no-op and always bring up the latest content."""
        published = factories.PollVersionFactory(content__language="en", state=constants.PUBLISHED)
        poll = published.content.poll
        draft = factories.PollVersionFactory(content__poll=poll, content__language="en")

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request(f"/?{modeladmin.content_pk_url_param}={published.content.pk}")
        request.user = self.get_superuser()
        # The ModelAdmin is a singleton: do not leak the requested content into later tests.
        self.addCleanup(setattr, modeladmin, "_requested_content_obj", None)
        modeladmin.get_grouping_from_request(request)

        obj = modeladmin.get_queryset(request).get(pk=poll.pk)

        # The prefetch cache holds the latest (draft) content ...
        self.assertIn(draft.content, obj._prefetched_contents)
        # ... but the explicitly requested (published) content is what gets shown.
        self.assertEqual(modeladmin.get_content_obj(obj), published.content)

    @skipUnless(CMS_SUPPORTS_CONTENT_PK_URL_PARAM, "django-cms < 5.1 cannot request a content object by pk")
    def test_get_content_obj_ignores_requested_content_of_other_grouper(self):
        """A content pk belonging to a different grouper must be ignored, so the
        change view falls back to the latest content of the grouper being edited."""
        draft = factories.PollVersionFactory(content__language="en")
        other = factories.PollVersionFactory(content__language="en", state=constants.PUBLISHED)

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"
        request = self.get_request(f"/?{modeladmin.content_pk_url_param}={other.content.pk}")
        request.user = self.get_superuser()
        # The ModelAdmin is a singleton: do not leak the requested content into later tests.
        self.addCleanup(setattr, modeladmin, "_requested_content_obj", None)
        modeladmin.get_grouping_from_request(request)

        obj = modeladmin.get_queryset(request).get(pk=draft.content.poll.pk)

        self.assertEqual(modeladmin.get_content_obj(obj), draft.content)

    def _skip_without_readonly_context(self, response):
        """Skip if django-cms does not expose ``can_change_content_obj`` for this admin.

        Before django-cms 5.0.11/5.1.2 (#8799) the key is only added for grouper admins
        with a ``language`` grouping field, and the test ``PollAdmin`` declares no
        ``extra_grouping_fields``. Probe the context instead of comparing versions: the
        fix spans two release lines, so no version boundary describes it.
        """
        if "can_change_content_obj" not in response.context:
            self.skipTest(
                "django-cms does not expose can_change_content_obj for grouper admins "
                "without a language grouping field"
            )

    @skipUnless(CMS_SUPPORTS_CONTENT_PK_URL_PARAM, "django-cms < 5.1 cannot request a content object by pk")
    def test_change_view_renders_requested_published_content_readonly(self):
        """Requesting the published content of a grouper that also has a newer draft
        must render that published content, and render it read-only."""
        published = factories.PollVersionFactory(content__language="en", state=constants.PUBLISHED)
        poll = published.content.poll
        factories.PollVersionFactory(content__poll=poll, content__language="en")

        modeladmin = admin.site._registry[Poll]
        # Going through the view sets the requested content on the ModelAdmin singleton:
        # do not leak it into later tests.
        self.addCleanup(setattr, modeladmin, "_requested_content_obj", None)
        url = self.get_admin_url(Poll, "change", poll.pk)
        with self.login_user_context(self.get_superuser()):
            response = self.client.get(
                f"{url}?{modeladmin.content_pk_url_param}={published.content.pk}"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["content_instance"], published.content)
        self._skip_without_readonly_context(response)
        self.assertFalse(response.context["can_change_content_obj"])

    def test_change_view_renders_latest_draft_editable(self):
        """Without a requested content pk the change view edits the latest content."""
        published = factories.PollVersionFactory(content__language="en", state=constants.PUBLISHED)
        poll = published.content.poll
        draft = factories.PollVersionFactory(content__poll=poll, content__language="en")

        url = self.get_admin_url(Poll, "change", poll.pk)
        with self.login_user_context(self.get_superuser()):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["content_instance"], draft.content)
        self._skip_without_readonly_context(response)
        self.assertTrue(response.context["can_change_content_obj"])

    def test_object_tools_render_on_grouper_change_view(self):
        """The versioning object-tools render on the grouper admin change form,
        driven by the ``content_instance`` exposed by the grouper admin, via the
        shared ``object_tools.html`` partial. For published content the 'New
        Draft' button is shown as a list item of the object-tools list. The
        'Preview' link is page-specific and is therefore not rendered on the
        grouper change form."""
        version = factories.PollVersionFactory(
            content__language="en", state=constants.PUBLISHED
        )
        poll = version.content.poll
        action_url = self.get_admin_url(
            PollsCMSConfig.versioning[0].version_model_proxy, "edit_redirect", version.pk
        )
        new_draft_url = f"{action_url}?force_admin=1"

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_admin_url(Poll, "change", poll.pk))

        self.assertEqual(200, response.status_code)
        soup = BeautifulSoup(response.content, "html.parser")
        object_tools = soup.select_one("ul.object-tools")
        self.assertIsNotNone(object_tools)
        # Every versioning tool must be rendered as a list item of the
        # object-tools list (not loose markup inside a nested element).
        tool_links = {
            a.get_text(strip=True): a
            for li in object_tools.find_all("li", recursive=False)
            for a in li.find_all("a", recursive=False)
        }
        self.assertIn("New Draft", tool_links)
        self.assertEqual(tool_links["New Draft"]["href"], new_draft_url)
        # The Preview link is page-specific and must not appear on the grouper
        self.assertNotIn("Preview", tool_links)
        # Other versioning object-tools are not applicable for published content
        self.assertNotIn("Publish", tool_links)
        self.assertNotIn("Revert", tool_links)

    def test_prepopulated_fields_add_change_add_sequence(self):
        """Reproduces the flow from issue #532: after visiting the change view
        of a published version the subsequent add view must still render, and
        the prepopulated fields must resolve to real form fields on add and to
        readonly on the published change view."""
        from cms.admin.utils import CONTENT_PREFIX

        modeladmin = admin.site._registry[Poll]
        modeladmin.language = "en"

        original_prep = modeladmin.__class__.prepopulated_fields
        # "name" (grouper) is prepopulated from "content__text" (content field).
        modeladmin.__class__.prepopulated_fields = {
            "name": (CONTENT_PREFIX + "text",),
        }
        add_url = reverse("admin:polls_poll_add") + "?language=en"

        try:
            with self.login_user_context(self.get_superuser()):
                # 1. Add view creates a draft version.
                response = self.client.post(
                    add_url,
                    data={
                        "name": "first-poll",
                        CONTENT_PREFIX + "poll": "",
                        CONTENT_PREFIX + "language": "en",
                        CONTENT_PREFIX + "text": "First poll text",
                    },
                )
                self.assertEqual(response.status_code, 302)
                poll = Poll.objects.get(name="first-poll")
                version = poll.pollcontent_set(manager="admin_manager").first().versions.first()
                self.assertEqual(version.state, constants.DRAFT)

                # 2. Publish the draft.
                version.publish(self.get_superuser())
                self.assertEqual(version.state, constants.PUBLISHED)

                # 3. Change view of the published version renders. The
                # prepopulated key "name" is a grouper field (still editable),
                # but its dependency "content__text" is readonly on a published
                # version, so the entry must be dropped from prepopulated_fields.
                change_url = reverse(
                    "admin:polls_poll_change", args=(poll.pk,)
                ) + "?language=en"
                response = self.client.get(change_url)
                self.assertEqual(response.status_code, 200)
                adminform = response.context["adminform"]
                self.assertNotIn(
                    CONTENT_PREFIX + "text",
                    adminform.form.fields,
                    "Readonly content field must not be in the rendered form",
                )
                self.assertIn(CONTENT_PREFIX + "text", adminform.readonly_fields)
                prepopulated_keys = [
                    entry["field"].name for entry in adminform.prepopulated_fields
                ]
                self.assertEqual(
                    prepopulated_keys,
                    [],
                    "prepopulated_fields with a readonly dependency must be dropped",
                )

                # 4. Add view after the change view renders, and the
                # prepopulated entry still resolves to real form fields.
                response = self.client.get(add_url)
                self.assertEqual(response.status_code, 200)
                adminform = response.context["adminform"]
                self.assertIn("name", adminform.form.fields)
                self.assertIn(CONTENT_PREFIX + "text", adminform.form.fields)
                self.assertNotIn("name", adminform.readonly_fields)
                self.assertNotIn(CONTENT_PREFIX + "text", adminform.readonly_fields)
                prepopulated_keys = [
                    entry["field"].name for entry in adminform.prepopulated_fields
                ]
                self.assertEqual(prepopulated_keys, ["name"])
                dependency_names = [
                    dep.name
                    for entry in adminform.prepopulated_fields
                    for dep in entry["dependencies"]
                ]
                self.assertEqual(dependency_names, [CONTENT_PREFIX + "text"])
        finally:
            modeladmin.__class__.prepopulated_fields = original_prep


class ListActionsTestCase(CMSTestCase):
    def setUp(self):
        self.modeladmin = admin.site._registry[PollContent]

    def test_edit_link(self):
        """
        The edit link should be shown when a version is editable. A published version can show an edit button
        which causes a new draft to be created.
        """
        content_model = factories.BlogContentWithVersionFactory()
        version = content_model.versions.last()
        request = self.get_request("/")
        request.user = self.get_superuser()
        menu_content = version.content

        func = self.modeladmin.get_admin_list_actions(request)
        edit_endpoint = reverse("admin:djangocms_versioning_pollcontentversion_edit_redirect", args=(version.pk,),)
        response = func(menu_content)

        self.assertIn("cms-action-btn", response)
        self.assertIn('title="Edit"', response)
        self.assertIn(edit_endpoint, response)

    def test_edit_link_inactive(self):
        """
        The edit link should not be shown for a user that does not have the edit permission.
        """
        content_model = factories.BlogContentWithVersionFactory()
        version = content_model.versions.last()
        request = self.get_request("/")
        request.user = self.get_staff_user_with_no_permissions()

        func = self.modeladmin.get_admin_list_actions(request)
        edit_endpoint = reverse("admin:djangocms_versioning_blogcontentversion_edit_redirect", args=(version.pk,),)
        response = func(version.content)

        # Without change permission the edit action is not offered at all
        self.assertNotIn('title="Edit"', response)
        self.assertNotIn(edit_endpoint, response)

    def test_valid_back_link(self):
        """The discard view upon get request replaces the link for the back button with
        a valid link given by back query parameter"""
        blogpost = BlogPostFactory()
        content = BlogContentFactory(
            blogpost=blogpost
        )
        version = BlogPostVersionFactory(
            content=content,
        )

        changelist = admin_reverse("djangocms_versioning_blogcontentversion_discard", args=(version.pk,))
        valid_url = admin_reverse(
            "cms_placeholder_render_object_preview",
            args=(version.content_type_id, version.object_id),
        )
        with self.login_user_context(self.get_superuser()):
            response = self.client.get(changelist + "?" + urlencode({"back": valid_url}))
            self.assertContains(response, valid_url)
            self.assertNotContains(response, version_list_url(version.content))

    def test_fake_back_link(self):
        """The discard view upon get request denies replacing the link for the back button with
        an invalid link given by back query parameter"""
        blogpost = BlogPostFactory()
        content = BlogContentFactory(
            blogpost=blogpost
        )
        version = BlogPostVersionFactory(
            content=content,
        )

        changelist = admin_reverse("djangocms_versioning_blogcontentversion_discard", args=(version.pk, ))
        with self.login_user_context(self.get_superuser()):
            response = self.client.get(changelist + "?back=/hijack_url")
            self.assertNotContains(response, "hijack_url")
            self.assertContains(response, version_list_url(version.content))

    unsafe_back_links = (
        # The paths of all of these resolve: scheme and host must be rejected
        "javascript://x/en/admin/%0aalert(document.domain)",
        "javascript:alert(document.domain)//en/admin/",
        "JaVaScRiPt://x/en/admin/%0aalert(1)",
        "data://x/en/admin/",
        "https://evil.example/en/admin/",
        "//evil.example/en/admin/",
        "/\\evil.example/en/admin/",
        "\\\\evil.example/en/admin/",
        "http:///evil.example/en/admin/",
    )

    def test_unsafe_back_link_on_confirmation_views(self):
        """The confirmation views ignore a back query parameter with a scheme or a host"""
        draft = BlogPostVersionFactory()
        published = BlogPostVersionFactory(state=constants.PUBLISHED)
        archived = BlogPostVersionFactory(state=constants.ARCHIVED)
        views = (
            ("discard", draft),
            ("archive", draft),
            ("unpublish", published),
            ("revert", archived),
        )
        with self.login_user_context(self.get_superuser()):
            for action, version in views:
                endpoint = admin_reverse(f"djangocms_versioning_blogcontentversion_{action}", args=(version.pk,))
                for back in self.unsafe_back_links:
                    with self.subTest(action=action, back=back):
                        response = self.client.get(endpoint + "?" + urlencode({"back": back}))
                        self.assertEqual(response.status_code, 200)
                        self.assertNotContains(response, escape(back))
                        self.assertEqual(response.context["back_url"], version_list_url(version.content))

    def test_unsafe_back_link_on_compare_view(self):
        """The compare view ignores a back query parameter with a scheme or a host"""
        version = BlogPostVersionFactory()
        endpoint = admin_reverse("djangocms_versioning_blogcontentversion_compare", args=(version.pk,))
        with self.login_user_context(self.get_superuser()):
            for back in self.unsafe_back_links:
                with self.subTest(back=back):
                    response = self.client.get(endpoint + "?" + urlencode({"back": back}))
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, escape(back))
                    self.assertEqual(response.context["return_url"], version_list_url(version.content))

    def test_valid_back_link_on_compare_view(self):
        """The compare view keeps an internal back link including its query string"""
        version = BlogPostVersionFactory()
        endpoint = admin_reverse("djangocms_versioning_blogcontentversion_compare", args=(version.pk,))
        valid_url = version_list_url(version.content) + "&foo=bar"
        with self.login_user_context(self.get_superuser()):
            response = self.client.get(endpoint + "?" + urlencode({"back": valid_url}))
        self.assertEqual(response.context["return_url"], valid_url)

    def test_back_link_with_script_prefix(self):
        """Back links of a deployment under a script prefix are accepted"""
        version = BlogPostVersionFactory()
        with override_script_prefix("/prefix/"):
            valid_url = version_list_url(version.content)
            self.assertTrue(valid_url.startswith("/prefix/"))
            request = RequestFactory().get("/", {"back": valid_url + "&foo=bar"})
            self.assertEqual(VersionAdmin.back_link(request, version), valid_url + "&foo=bar")
            request = RequestFactory().get("/", {"back": "https://evil.example" + valid_url})
            self.assertEqual(VersionAdmin.back_link(request, version), valid_url)

class VersioningAdminButtonsTestCase(CMSTestCase):
    def _get_versioning_url(self, version, action, versionable=PollsCMSConfig.versioning[0]):
        """Helper method to return the expected action url
        """
        admin_url = self.get_admin_url(
            versionable.version_model_proxy, action, version.pk
        )
        return admin_url

    def get_change_view_url(self, content):
        return self.get_admin_url(
            content.__class__,
            "change",
            content.pk,
        )

    def test_buttons_in_draft_changeview(self):
        """Only publish button should be visible in draft mode"""
        version = PollVersionFactory(state=constants.DRAFT)
        action_url = self._get_versioning_url(version, "publish")
        next_url = self.get_change_view_url(version.content)
        expected_button = ('<a class="accent cms-form-post-method" '
                           f'href="{action_url}?next={next_url}">Publish</a>')

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_change_view_url(version.content))

        self.assertContains(response, expected_button)
        self.assertNotContains(response, "Revert")
        self.assertNotContains(response, "New Draft")

    def test_buttons_in_published_changeview(self):
        """Only revert button should be visible in published mode"""
        version = PollVersionFactory(state=constants.PUBLISHED)
        action_url = self._get_versioning_url(version, "edit_redirect")
        expected_button = ('<a class="accent cms-form-post-method" '
                           f'href="{action_url}?force_admin=1">New Draft</a>')

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_change_view_url(version.content))

        self.assertContains(response, expected_button)
        self.assertNotContains(response, "Revert")
        self.assertNotContains(response, "Publish")

    def test_buttons_in_unpublished_changeview(self):
        """Only revert button should be visible in unpublished mode"""
        version = PollVersionFactory(state=constants.UNPUBLISHED)
        action_url = self._get_versioning_url(version, "revert")
        next_url = self.get_change_view_url(version.content)
        expected_button = f'<a href="{action_url}?next={next_url}">Revert</a>'

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_change_view_url(version.content))

        self.assertContains(response, expected_button)
        self.assertNotContains(response, "New Draft")
        self.assertNotContains(response, "Publish")

    def test_buttons_in_archived_changeview(self):
        """Only revert button should be visible in archived mode"""
        version = PollVersionFactory(state=constants.ARCHIVED)
        action_url = self._get_versioning_url(version, "revert")
        next_url = self.get_change_view_url(version.content)
        expected_button = f'<a href="{action_url}?next={next_url}">Revert</a>'

        with self.login_user_context(self.get_superuser()):
            response = self.client.get(self.get_change_view_url(version.content))

        self.assertContains(response, expected_button)
        self.assertNotContains(response, "New Draft")
        self.assertNotContains(response, "Publish")

    def test_object_tools_render_on_page_change_view(self):
        """Regression test: the versioning object-tools must render on the
        ``cms.PageContent`` admin change form.

        The page admin exposes the edited content object as ``original`` (it does
        not set ``content_instance``), so the page change form has to pass it to
        the shared ``object_tools.html`` partial for the versioning buttons to
        appear. On top of the buttons, the page-specific 'Preview' link is
        rendered with the sideframe-closing behaviour (``js-close-sideframe`` and
        ``target="_parent"``). Without the change form passing ``original`` the
        object-tools list comes up empty.
        """
        from cms.api import create_page

        superuser = self.get_superuser()
        page = create_page("regression", "page.html", "en", created_by=superuser)
        content = page.pagecontent_set(manager="admin_manager").current_content().first()
        version = content.versions.first()
        publish_url = self.get_admin_url(
            VersioningCMSConfig.versioning[0].version_model_proxy, "publish", version.pk
        )

        with self.login_user_context(superuser):
            response = self.client.get(
                self.get_admin_url(content.__class__, "change", content.pk)
            )

        self.assertEqual(200, response.status_code)
        soup = BeautifulSoup(response.content, "html.parser")
        tool_links = {
            a.get_text(strip=True): a
            for ul in soup.select("ul.object-tools")
            for li in ul.find_all("li", recursive=False)
            for a in li.find_all("a", recursive=False)
        }
        # Versioning buttons render for the draft page content (driven by ``original``)
        self.assertIn("Publish", tool_links)
        self.assertEqual(tool_links["Publish"]["href"].split("?")[0], publish_url)
        self.assertIn("Versions", tool_links)
        # The page-specific Preview link is present and closes the sideframe
        self.assertIn("Preview", tool_links)
        preview = tool_links["Preview"]
        self.assertTrue(preview["href"])
        self.assertIn("js-close-sideframe", preview.get("class", []))
        self.assertEqual(preview.get("target"), "_parent")
        # Buttons not applicable to a draft version must be absent
        self.assertNotIn("New Draft", tool_links)
        self.assertNotIn("Revert", tool_links)


class GrouperAdminPerformanceTestCase(CMSTestCase):
    """Test to ensure Poll GrouperAdmin changelist_view queries are optimized"""

    def setUp(self):
        super().setUp()
        # Pre-cache site to get consistent query counts across tests
        from django.contrib.sites.models import Site
        Site.objects.get_current()

    def test_poll_grouper_changelist_queries_are_optimized(self):
        """Pin the number of queries for Poll GrouperAdmin changelist to prevent regressions"""
        # Create test data: 5 polls with 2 versions each (draft + published)
        for _i in range(5):
            # Create published version
            published = PollVersionFactory(state=constants.PUBLISHED)
            # Create draft version for same poll
            PollVersionFactory(
                content__poll=published.content.poll,
                content__language=published.content.language,
                state=constants.DRAFT,
            )

        from djangocms_versioning.test_utils.polls.admin import PollAdmin
        from djangocms_versioning.test_utils.polls.models import Poll

        poll_admin = PollAdmin(Poll, admin.site)

        # Create request
        factory = RequestFactory()
        request = factory.get("/admin/polls/poll/")
        request.session = {}
        request.user = self.get_superuser()

        # Pin the number of queries
        # Expected queries should remain constant due to prefetch optimization
        # 1. Count query for pagination
        # 2. Count query (duplicate from admin)
        # 3. Main queryset with subqueries for content annotations
        # 4. django CMS 5.0.7+: Prefetch content
        with self.assertNumQueries(3 if PackageVersion(cms_version) < PackageVersion("5.0.7") else 4):
            response = poll_admin.changelist_view(request)
            # Force evaluation of queryset
            list(response.context_data["cl"].result_list)

    def test_poll_changelist_with_many_versions_scales_well(self):
        """Ensure query count doesn't increase with more versions per poll"""
        # Create 1 poll with many versions
        poll_version = PollVersionFactory(state=constants.PUBLISHED)
        poll = poll_version.content.poll

        # Add 10 more versions (archived)
        for _ in range(10):
            PollVersionFactory(
                content__poll=poll,
                content__language=poll_version.content.language,
                state=constants.ARCHIVED,
            )

        from djangocms_versioning.test_utils.polls.admin import PollAdmin
        from djangocms_versioning.test_utils.polls.models import Poll

        poll_admin = PollAdmin(Poll, admin.site)

        factory = RequestFactory()
        request = factory.get("/admin/polls/poll/")
        request.user = self.get_superuser()
        request.session = {}

        # Query count should remain the same regardless of version count
        # because of prefetch optimization
        with self.assertNumQueries(3 if PackageVersion(cms_version) < PackageVersion("5.0.7") else 4):
            response = poll_admin.changelist_view(request)
            list(response.context_data["cl"].result_list)


class DiscardRedirectTestCase(CMSTestCase):
    """After a confirmed discard the user returns to where the discard was started."""

    def setUp(self):
        self.user = self.get_superuser()
        # create_page (unlike the factory) gives the page a url on all supported cms versions
        page = create_page("Discard test", "page.html", "en", created_by=self.user)
        self.published = Version.objects.get_for_content(page.pagecontent_set(manager="admin_manager").get())
        self.published.publish(self.user)
        self.draft = self.published.copy(self.user)
        self.discard_url = admin_reverse(
            "djangocms_versioning_pagecontentversion_discard", args=(self.draft.pk,)
        )

    def discard(self, **params):
        url = self.discard_url + ("?" + urlencode(params) if params else "")
        with self.login_user_context(self.user):
            response = self.client.post(url, {"discard": "1"})
        self.assertFalse(Version.objects.filter(pk=self.draft.pk).exists())
        self.assertEqual(response.status_code, 302)
        return response.url

    def test_discard_redirects_to_published_page(self):
        live_url = self.published.content.page.get_absolute_url("en")
        self.assertTrue(live_url)

        with patch.object(djangocms_versioning.admin.conf, "ON_PUBLISH_REDIRECT", "published"):
            self.assertEqual(self.discard(), live_url)

    def test_discard_redirects_to_preview_of_published_version(self):
        with patch.object(djangocms_versioning.admin.conf, "ON_PUBLISH_REDIRECT", "preview"):
            self.assertEqual(self.discard(), helpers.get_preview_url(self.published.content))

    def test_discard_redirects_to_version_list_if_configured(self):
        with patch.object(djangocms_versioning.admin.conf, "ON_PUBLISH_REDIRECT", "versions"):
            self.assertEqual(self.discard(), version_list_url(self.published.content))

    def test_discard_redirects_to_version_list_without_published_version(self):
        self.published.unpublish(self.user)

        with patch.object(djangocms_versioning.admin.conf, "ON_PUBLISH_REDIRECT", "published"):
            self.assertEqual(self.discard(), version_list_url(self.published.content))

    def test_discard_redirects_to_next(self):
        """The version list and the indicator menus pass their own url as next parameter"""
        next_url = version_list_url(self.published.content)

        self.assertEqual(self.discard(next=next_url), next_url)

    def test_discard_ignores_invalid_next(self):
        live_url = self.published.content.page.get_absolute_url("en")

        for next_url in (
            "https://example.com/en/admin/",
            "//example.com/en/admin/",
            "/not-a-valid-url",
            "/\\example.com/en/admin/",  # Browsers read the backslash as a slash
            "\\\\example.com/en/admin/",
            "http://[",  # Malformed: urlparse raises a ValueError
        ):
            with self.subTest(next=next_url):
                self.draft = self.published.copy(self.user)
                self.discard_url = admin_reverse(
                    "djangocms_versioning_pagecontentversion_discard", args=(self.draft.pk,)
                )
                self.assertEqual(self.discard(next=next_url), live_url)

    def test_discard_redirects_to_next_with_script_prefix(self):
        """A next url carries the script prefix if the project is not deployed at the root"""
        next_url = "/prefix" + version_list_url(self.published.content)
        # The test client takes the path without the script prefix
        url = self.discard_url + "?" + urlencode({"next": next_url})

        # The test client does not set the script prefix from SCRIPT_NAME
        with self.login_user_context(self.user), override_script_prefix("/prefix/"):
            response = self.client.post(url, {"discard": "1"}, SCRIPT_NAME="/prefix")

        self.assertFalse(Version.objects.filter(pk=self.draft.pk).exists())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, next_url)

    def test_discard_last_version_ignores_next(self):
        version = factories.PageVersionFactory(content__language="en")
        self.draft = version
        self.discard_url = admin_reverse(
            "djangocms_versioning_pagecontentversion_discard", args=(version.pk,)
        )

        redirect_url = self.discard(next=version_list_url(version.content))

        self.assertEqual(redirect_url, helpers.get_admin_url(PageContent, "changelist"))

    def test_indicator_menu_discard_returns_to_origin(self):
        from djangocms_versioning.indicators import content_indicator_menu

        back = admin_reverse("cms_pagecontent_changelist") + "?language=en"
        request = RequestFactory().get(back)
        request.user = self.user

        menu = content_indicator_menu(request, "dirty", [self.draft, self.published], back=back)

        discard_urls = [entry[2] for entry in menu if "/discard/" in entry[2]]
        self.assertEqual(len(discard_urls), 1)
        query = parse_qs(urlparse(discard_urls[0]).query)
        self.assertEqual(query, {"back": [back], "next": [back]})

