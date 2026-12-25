import copy

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.utils import timezone
from django.utils.formats import localize
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMField, can_proceed, transition

from . import constants, versionables
from .conditions import (
    Conditions,
    draft_is_locked,
    draft_is_not_locked,
    in_state,
    is_not_locked,
    user_can_change,
    user_can_publish,
    user_can_unlock,
)
from .conf import ALLOW_DELETING_VERSIONS, LOCK_VERSIONS
from .operations import send_post_version_operation, send_pre_version_operation

try:
    from djangocms_internalsearch.helpers import emit_content_change
except ImportError:
    emit_content_change = None


not_draft_error = _("This version is not a draft: to make changes create a new draft")
lock_error_message = _("The latest version is locked by {user}")
lock_draft_error_message = _("The draft version is locked by {user}")
change_permission_error = _("You do not have change permissions")
permission_error_message = _("You do not have permission to perform this action")


def PROTECT_IF_PUBLIC_VERSION(collector, field, sub_objs, using):
    public_objs = sub_objs.filter(state=constants.PUBLISHED)
    if public_objs.exists():
        raise models.ProtectedError(
            f"Cannot delete some instances of model '{field.remote_field.model.__name__}' because they are "
            f"referenced through a protected foreign key: '{sub_objs[0].__class__.__name__}.{field.name}'",
            public_objs,
        )
    models.SET_NULL(collector, field, sub_objs, using)


def allow_deleting_versions(collector, field, sub_objs, using):
    if ALLOW_DELETING_VERSIONS == constants.DELETE_NON_PUBLIC_ONLY:
        PROTECT_IF_PUBLIC_VERSION(collector, field, sub_objs, using)
    elif ALLOW_DELETING_VERSIONS == constants.DELETE_ANY or ALLOW_DELETING_VERSIONS is True:
        # Backwards compatibility: True means DELETE_ANY
        models.SET_NULL(collector, field, sub_objs, using)
    else:
        models.PROTECT(collector, field, sub_objs, using)


class VersionQuerySet(models.QuerySet):
    def get_for_content(self, content_object):
        """Returns Version object corresponding to provided content object
        """
        if hasattr(content_object, "_version_cache"):
            return content_object._version_cache
        versionable = versionables.for_content(content_object)
        version = self.get(
            object_id=content_object.pk, content_type__in=versionable.content_types
        )
        version._state.fields_cache["content"] = content_object
        content_object._version_cache = version
        return version

    def filter_by_grouper(self, grouper_object):
        """Returns a list of Version objects for the provided grouper
        object
        """
        versionable = versionables.for_grouper(grouper_object)
        return self.filter_by_grouping_values(
            versionable, **{versionable.grouper_field_name: grouper_object}
        )

    def filter_by_grouping_values(self, versionable, **kwargs):
        """Returns a list of Version objects for the provided grouping
        values (unique grouper version list)
        """
        content_objects = versionable.for_grouping_values(**kwargs)
        return self.filter(
            object_id__in=content_objects, content_type__in=versionable.content_types
        )

    def filter_by_content_grouping_values(self, content):
        """Returns a list of Version objects for grouping values taken
        from provided content object. In other words:
        it uses the content instance property values as filter parameters
        """
        versionable = versionables.for_content(content)
        content_objects = versionable.for_content_grouping_values(content)
        return self.filter(
            object_id__in=content_objects, content_type__in=versionable.content_types
        )


class Version(models.Model):

    created = models.DateTimeField(auto_now_add=True, verbose_name=_("Created"))
    modified = models.DateTimeField(default=timezone.now, verbose_name=_("Modified"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=_("author")
    )
    number = models.CharField(max_length=11, verbose_name="#")
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.PROTECT,
        related_name="cms_versions"
    )
    object_id = models.PositiveIntegerField()
    content = GenericForeignKey("content_type", "object_id")
    state = FSMField(
        default=constants.DRAFT,
        choices=constants.VERSION_STATES,
        verbose_name=_("status"),
        protected=True,
    )
    locked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,  # Deleting a user removes the lock
        null=True,
        default=None,
        verbose_name=_("locked by"),
        related_name="locking_users",
    )

    source = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=allow_deleting_versions,
        verbose_name=_("source"),
    )
    objects = VersionQuerySet.as_manager()

    class Meta:
        unique_together = ("content_type", "object_id")
        permissions = (
            ("delete_versionlock", "Can unlock version"),
        )

    def __str__(self):
        state = dict(constants.VERSION_STATES).get(self.state, self.state)
        if self.object_id:
            try:
                return f"Version #{self.pk} ({state}) of {self.content}"
            except Exception:
                # In case the content object cannot be stringified
                pass
        return f"Version #{self.pk} ({state})"

    def verbose_name(self):
        return _("Version #{number} ({state} {date})").format(
            number=self.number,
            state=dict(constants.VERSION_STATES)[self.state],
            date=localize(self.created, settings.DATETIME_FORMAT),
        )

    def short_name(self):
        return _("Version #{number} ({state})").format(
            number=self.number, state=dict(constants.VERSION_STATES)[self.state]
        )

    def locked_message(self):
        if self.locked_by:
            return _("Locked by %(user)s") % {"user": self.locked_by}
        return ""

    def is_unlocked_for_user(self, user) -> bool:
        """Return ``True`` if this version has no lock or is locked to ``user``."""
        return self.locked_by_id is None or self.locked_by_id == user.pk

    def get_latest_draft_version(self):
        """Return the latest draft version for this version's grouping, caching
        the result on the content object."""
        if getattr(self.content, "content_is_latest", False):
            return self if self.state == constants.DRAFT else None
        if (
            not hasattr(self.content, "_latest_draft_version")
            or getattr(self.content._latest_draft_version, "state", constants.DRAFT)
            != constants.DRAFT
        ):
            drafts = Version.objects.filter_by_content_grouping_values(
                self.content
            ).filter(state=constants.DRAFT)
            self.content._latest_draft_version = drafts.first()
        return self.content._latest_draft_version

    def _clear_content_version_caches(self):
        content = self._state.fields_cache.get("content")
        if content is None:
            return
        for attr in ("_version_cache", "_latest_draft_version"):
            if hasattr(content, attr):
                delattr(content, attr)

    def delete(self, using=None, keep_parents=False):
        """Deleting a version deletes the grouper
        as well if we are deleting the last version."""

        def get_grouper_name(ContentModel, GrouperModel):
            for field in ContentModel._meta.fields:
                if getattr(field, "related_model", None) == GrouperModel:
                    return field.name

        grouper = self.grouper
        ContentModel = self.content._meta.model

        grouper_name = get_grouper_name(ContentModel, grouper._meta.model)
        querydict = {f"{grouper_name}__pk": grouper.pk}
        count = ContentModel._original_manager.filter(**querydict).count()

        self.content.delete()
        deleted = super().delete(using=using, keep_parents=keep_parents)
        deleted[1]["last"] = False
        if count == 1:
            grouper.delete()
            deleted[1]["last"] = True
        return deleted

    def save(self, **kwargs):
        created = not self.pk
        # On version creation
        if created:
            # trigger pre operation signal
            action_token = send_pre_version_operation(
                constants.OPERATION_DRAFT, version=self
            )
            # Set the version number
            self.number = self.make_version_number()
        if self.pk is None and self.state == constants.DRAFT:
            # A new draft version is locked by default
            if LOCK_VERSIONS and self.locked_by is None:
                # create a lock
                self.locked_by = self.created_by
        elif self.state != constants.DRAFT:
            # A any other state than draft has no lock, an existing lock should be removed
            self.locked_by = None

        super().save(**kwargs)
        self._clear_content_version_caches()
        # Only one draft version is allowed per unique grouping values.
        # Set all other drafts to archived
        if self.state == constants.DRAFT:
            if created:
                pks_for_grouping_values = self.versionable.for_content_grouping_values(
                    self.content
                ).values_list("pk", flat=True)
                to_archive = Version.objects.exclude(pk=self.pk).filter(
                    state=constants.DRAFT,
                    object_id__in=pks_for_grouping_values,
                    content_type=self.content_type,
                )
                for version in to_archive:
                    version.archive(self.created_by)
                on_draft_create = self.versionable.on_draft_create
                if on_draft_create:
                    on_draft_create(self)
                # trigger post operation signal
                send_post_version_operation(
                    constants.OPERATION_DRAFT, version=self, token=action_token
                )
            if emit_content_change:
                emit_content_change(self.content, created=created)

    def make_version_number(self):
        """
        Create a version number for each version
        """
        # Get the latest version object
        latest_version = (
            Version.objects.filter_by_content_grouping_values(self.content)
            .order_by("-pk")
            .first()
        )
        # If no previous version exists start at 1
        if not latest_version:
            return 1
        return int(latest_version.number) + 1

    @property
    def versionable(self):
        """Helper property to get the versionable for the content type
        of the version
        """
        return versionables.for_content(self.content)

    def convert_to_proxy(self):
        """Returns a copy of current Version object, but as an instance
        of its correct proxy model"""

        cache = self._state.fields_cache
        del self._state.fields_cache  # Remove cache before creating deep copy
        new_obj = copy.deepcopy(self)
        new_obj._state.fields_cache = cache  # Recover caches
        self._state.fields_cache = cache  # Recover caches
        new_obj.__class__ = self.versionable.version_model_proxy
        return new_obj

    @property
    def grouper(self):
        """Helper property to get the grouper for the version
        """
        return getattr(self.content, self.versionable.grouper_field_name)

    @transaction.atomic
    def copy(self, created_by):
        """Creates a new Version object, with a copy of the related
        content object.
        Allows customization of how the content object will be copied
        when specified in cms_config.py

        This method needs to be run in a transaction due to the fact that if
        models are partially created in the copy method a version is not attached.
        It needs to be that if anything goes wrong we should roll back the entire task.
        We shouldn't leave this to package developers to know to add this feature
        because not doing so leaves the db and versioning in a corrupt state where
        content models exist without a version.
        """
        copy_function = versionables.for_content(self.content).copy_function
        new_content = copy_function(self.content)

        new_version = Version.objects.create(
            content=new_content, source=self, created_by=created_by,
            **({"locked_by": created_by} if LOCK_VERSIONS else {}),
        )
        return new_version

    check_archive = Conditions(
        [
            user_can_change(change_permission_error),
            in_state([constants.DRAFT], _("Version is not in draft state")),
            is_not_locked(lock_error_message),
        ]
    )

    def can_be_archived(self):
        return can_proceed(self._set_archive)

    def archive(self, user):
        """Change state to ARCHIVED"""
        # trigger pre operation signal
        action_token = send_pre_version_operation(
            constants.OPERATION_ARCHIVE, version=self
        )
        self._set_archive(user)
        self.modified = timezone.now()
        self.save()
        StateTracking.objects.create(
            version=self,
            old_state=constants.DRAFT,
            new_state=constants.ARCHIVED,
            user=user,
        )
        on_archive = self.versionable.on_archive
        if on_archive:
            on_archive(self)
        # trigger post operation signal
        send_post_version_operation(
            constants.OPERATION_ARCHIVE, version=self, token=action_token
        )
        if emit_content_change:
            emit_content_change(self.content)

    @transition(
        field=state,
        source=constants.DRAFT,
        target=constants.ARCHIVED,
        permission=check_archive.as_bool,
    )
    def _set_archive(self, user):
        """State machine transition method for moving version
        from DRAFT to ARCHIVED state.

        Please refrain from modifying data in this method, as
        state change is not guaranteed to be saved (making it
        possible to be left with inconsistent data)"""
        pass

    check_publish = Conditions(
        [
            user_can_publish(_("You do not have publish permissions")),
            in_state([constants.DRAFT], _("Version is not in draft state")),
        ]
    )

    def can_be_published(self):
        return can_proceed(self._set_publish)

    @transaction.atomic
    def publish(self, user):
        """Change state to PUBLISHED and unpublish currently
        published versions

        Runs in a transaction so that a failing on_publish hook (e.g. a URL
        collision detected by the cms) rolls back the state change."""
        # trigger pre operation signal
        action_token = send_pre_version_operation(
            constants.OPERATION_PUBLISH, version=self
        )
        self._set_publish(user)
        self.modified = timezone.now()
        self.save()
        StateTracking.objects.create(
            version=self,
            old_state=constants.DRAFT,
            new_state=constants.PUBLISHED,
            user=user,
        )
        # Only one published version is allowed per unique grouping values.
        # Set all other published versions to unpublished
        pks_for_grouping_values = self.versionable.for_content_grouping_values(
            self.content
        ).values_list("pk", flat=True)
        to_unpublish = Version.objects.exclude(pk=self.pk).filter(
            state=constants.PUBLISHED,
            object_id__in=pks_for_grouping_values,
            content_type=self.content_type,
        )
        for version in to_unpublish:
            version.unpublish(user, to_be_published=self)
        on_publish = self.versionable.on_publish
        if on_publish:
            on_publish(self)
        # trigger post operation signal
        send_post_version_operation(
            constants.OPERATION_PUBLISH,
            version=self,
            token=action_token,
            unpublished=list(to_unpublish),
        )
        if emit_content_change:
            emit_content_change(self.content)

    @transition(
        field=state,
        source=constants.DRAFT,
        target=constants.PUBLISHED,
        permission=check_publish.as_bool,
    )
    def _set_publish(self, user):
        """State machine transition method for moving version
        from DRAFT to PUBLISHED state.

        Please refrain from modifying data in this method, as
        state change is not guaranteed to be saved (making it
        possible to be left with inconsistent data)"""
        pass

    check_unpublish = Conditions([
        user_can_publish(_("You do not have unpublish permissions")),
        in_state([constants.PUBLISHED], _("Version is not in published state")),
        draft_is_not_locked(lock_draft_error_message),
    ])

    def can_be_unpublished(self):
        return can_proceed(self._set_unpublish)

    @transaction.atomic
    def unpublish(self, user, to_be_published=None):
        """Change state to UNPUBLISHED"""
        # trigger pre operation signal
        action_token = send_pre_version_operation(
            constants.OPERATION_UNPUBLISH, version=self, to_be_published=to_be_published
        )
        self._set_unpublish(user)
        self.modified = timezone.now()
        self.save()
        StateTracking.objects.create(
            version=self,
            old_state=constants.PUBLISHED,
            new_state=constants.UNPUBLISHED,
            user=user,
        )
        on_unpublish = self.versionable.on_unpublish
        if on_unpublish:
            on_unpublish(self)
        # trigger post operation signal
        send_post_version_operation(
            constants.OPERATION_UNPUBLISH,
            version=self,
            token=action_token,
            to_be_published=to_be_published,
        )
        if emit_content_change:
            emit_content_change(self.content)

    @transition(
        field=state,
        source=constants.PUBLISHED,
        target=constants.UNPUBLISHED,
        permission=check_unpublish.as_bool,
    )
    def _set_unpublish(self, user):
        """State machine transition method for moving version
        from PUBLISHED to UNPUBLISHED state.

        Please refrain from modifying data in this method, as
        state change is not guaranteed to be saved (making it
        possible to be left with inconsistent data)"""
        pass

    def has_publish_permission(self, user) -> bool:
        """
        Check if the given user has permission to publish.

        Args:
            user (User): The user to check for permission.

        Returns:
            bool: True if the user has publish permission, False otherwise.
        """
        return self._has_permission("publish", user)

    def has_change_permission(self, user) -> bool:
        """
        Check whether the given user has permission to change the object.

        Parameters:
            user (User): The user for which permission needs to be checked.

        Returns:
            bool: True if the user has permission to change the object, False otherwise.
        """
        return self._has_permission("change", user)

    def has_view_permission(self, user) -> bool:
        """
        Check whether the given user has permission to view the content of this
        version, independent of the version's state.

        Uses the content's ``has_view_permission`` or ``has_placeholder_view_permission``
        methods if available. Page contents can be viewed by anyone who can view the page.
        Falls back to Django's view or change permission for the content object (model-level
        or object-level), and finally to the content's ``has_change_permission`` or
        ``has_placeholder_change_permission`` methods, since change implies view.

        Parameters:
            user (User): The user for which permission needs to be checked.

        Returns:
            bool: True if the user has permission to view the content, False otherwise.
        """
        from cms.models import PageContent

        content = self.content
        if hasattr(content, "has_view_permission"):
            return content.has_view_permission(user)
        if hasattr(content, "has_placeholder_view_permission"):
            # Available for PageContent since django CMS 5.1
            return content.has_placeholder_view_permission(user)
        if isinstance(content, PageContent):
            return content.page.has_view_permission(user)
        # Fallback: Django perms, model-level or object-level (change implies view)
        opts = content._meta
        perms = [f"{opts.app_label}.{action}_{opts.model_name}" for action in ("view", "change")]
        if any(user.has_perm(perm) or user.has_perm(perm, content) for perm in perms):
            return True
        # Final fallback: the content's own change permission hooks (change implies view)
        for hook in ("has_change_permission", "has_placeholder_change_permission"):
            if hasattr(content, hook):
                return getattr(content, hook)(user)
        return False

    def _has_permission(self, perm: str, user) -> bool:
        """
        Check if the user has the specified permission for the content by
        checking the content's has_publish_permission, has_placeholder_change_permission,
        or has_change_permission methods.

        Falls back to Djangos change permission for the content object.
        """
        if perm == "publish" and hasattr(self.content, "has_publish_permission"):
            # First try explicit publish permission
            return self.content.has_publish_permission(user)
        if hasattr(self.content, "has_change_permission"):
            # First fallback: change permissions
            return self.content.has_change_permission(user)
        if hasattr(self.content, "has_placeholder_change_permission"):
            # Second fallback: placeholder change permissions - works for PageContent
            return self.content.has_placeholder_change_permission(user)
        # final fallback: Django perms
        return user.has_perm(f"{self.content._meta.app_label}.change_{self.content._meta.model_name}")

    check_modify = Conditions(
        [
            in_state([constants.DRAFT], not_draft_error),
            user_can_change(change_permission_error),
            draft_is_not_locked(lock_draft_error_message),
            user_can_unlock(_("You do not have unlock permissions")),
        ]
    )
    check_revert = Conditions(
        [
            user_can_change(change_permission_error),
            in_state(
                [constants.ARCHIVED, constants.UNPUBLISHED],
                _("Version is not in archived or unpublished state"),
            ),
            draft_is_not_locked(lock_draft_error_message),
        ]
    )
    check_discard = Conditions(
        [
            in_state([constants.DRAFT], not_draft_error),
            user_can_change(change_permission_error),
            is_not_locked(lock_error_message),
        ]
    )
    check_edit_redirect = Conditions(
        [
            in_state(
                [constants.DRAFT, constants.PUBLISHED],
                _("Version is not in draft or published state"),
            ),
            user_can_change(change_permission_error),
            draft_is_not_locked(lock_draft_error_message),
        ]
    )
    check_lock = Conditions(
        [
            in_state([constants.DRAFT], not_draft_error),
            is_not_locked(_("Version is already locked"))
        ]
    )
    check_unlock = Conditions(
        [
            in_state([constants.DRAFT, constants.PUBLISHED], not_draft_error),
            draft_is_locked(_("Draft version is not locked"))

        ]
    )


class StateTracking(models.Model):
    version = models.ForeignKey(Version, on_delete=models.CASCADE)
    date = models.DateTimeField(auto_now_add=True)
    old_state = models.CharField(max_length=100, choices=constants.VERSION_STATES)
    new_state = models.CharField(max_length=100, choices=constants.VERSION_STATES)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
