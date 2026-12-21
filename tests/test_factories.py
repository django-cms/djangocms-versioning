from cms.models import Page
from cms.test_utils.testcases import CMSTestCase

from djangocms_versioning.test_utils.factories import (
    PageFactory,
    PageVersionFactory,
    TreeNode,
)


def tree_obj(page):
    """The object carrying the tree fields: the node (django CMS 4.1) or the page."""
    return page.node if TreeNode else page


class PageFactoryTreeTestCase(CMSTestCase):
    def test_pages_are_valid_root_nodes(self):
        nodes = [tree_obj(PageFactory()) for _ in range(3)]

        for node in nodes:
            with self.subTest(path=node.path):
                self.assertEqual(node.depth, 1)
                self.assertEqual(len(node.path), node.steplen)
                self.assertTrue(node.is_root())
                self.assertIsNone(node.get_parent())
        self.assertEqual(len({node.path for node in nodes}), 3)

    def test_explicit_path_is_kept_and_depth_derived(self):
        parent = tree_obj(PageFactory(**{"node__path" if TreeNode else "path": "0005"}))
        child_kwargs = {"path": "00050001", "parent": parent}
        if TreeNode:
            child_kwargs = {f"node__{key}": value for key, value in child_kwargs.items()}
        child = tree_obj(PageFactory(**child_kwargs))

        self.assertEqual((parent.path, parent.depth), ("0005", 1))
        self.assertEqual((child.path, child.depth), ("00050001", 2))

    def test_page_can_be_deleted(self):
        # Deleting looks up the ancestors implied by the path: a random path
        # longer than one step used to raise Page.DoesNotExist here.
        PageFactory()
        page = PageVersionFactory().content.page

        tree_obj(page).delete()

        self.assertFalse(Page.objects.filter(pk=page.pk).exists())
