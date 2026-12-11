import unittest

from scripts.check_langgraph_client import REASON, violations


class LangGraphClientCheckTests(unittest.TestCase):
    def test_reports_added_imports_aliases_and_calls_with_locations(self):
        diff = """diff --git a/openswe/example.py b/openswe/example.py
--- a/openswe/example.py
+++ b/openswe/example.py
@@ -1 +1,2 @@
-import os
+from openswe.utils.thread_ops import langgraph_client as legacy_client
+client = legacy_client()
@@ -20,0 +22,5 @@
+client = langgraph_client()
+client = get_langgraph_client()
+from langgraph_sdk import get_client
+await get_client().threads.update(thread_id, metadata={})
+from langgraph_sdk.client import LangGraphClient
"""
        self.assertEqual(
            violations(diff.splitlines()),
            [f"openswe/example.py:{line}: {REASON}" for line in (1, 22, 23, 24, 25, 26)],
        )

    def test_allows_removal_and_unchanged_legacy_uses(self):
        diff = """diff --git a/openswe/example.py b/openswe/example.py
--- a/openswe/example.py
+++ b/openswe/example.py
@@ -1,3 +1,3 @@
 client = langgraph_client()
-client = get_langgraph_client()
+client = mda_client()
 value = client
"""
        self.assertEqual(violations(diff.splitlines()), [])

    def test_allows_an_edited_line_that_keeps_its_references_but_not_a_new_one(self):
        diff = """diff --git a/openswe/example.py b/openswe/example.py
--- a/openswe/example.py
+++ b/openswe/example.py
@@ -3 +3 @@
-from openswe.utils.thread_ops import langgraph_client, queue_message_for_thread
+from openswe.utils.thread_ops import langgraph_client
@@ -40,0 +41 @@
+client = langgraph_client()
@@ -50 +51,2 @@
-client = langgraph_client()
+    client = langgraph_client()
+other = langgraph_client()
@@ -60 +62 @@
-thread = await langgraph_client().threads.get(thread_id)
+await langgraph_client().threads.update(thread_id, metadata=metadata)
@@ -70 +72 @@
-from openswe.utils.thread_ops import langgraph_client
+from openswe.utils.thread_ops import get_langgraph_client, langgraph_client
@@ -80 +82,4 @@
-client = langgraph_client()
+if ready:
+    client = langgraph_client()
+else:
+    client = langgraph_client()
"""
        self.assertEqual(
            violations(diff.splitlines()),
            [f"openswe/example.py:{line}: {REASON}" for line in (41, 52, 62, 72, 85)],
        )

    def test_allows_an_explained_exception_but_not_a_bare_marker(self):
        diff = """diff --git a/openswe/example.py b/openswe/example.py
--- a/openswe/example.py
+++ b/openswe/example.py
@@ -0,0 +1,2 @@
+return LangGraphClient(http)  # langgraph-client: MDA writes on pooled connections
+return LangGraphClient(http)  # langgraph-client:
"""
        self.assertEqual(violations(diff.splitlines()), [f"openswe/example.py:2: {REASON}"])

    def test_allows_dropping_url_to_go_in_process_but_not_a_new_call(self):
        diff = """diff --git a/openswe/example.py b/openswe/example.py
--- a/openswe/example.py
+++ b/openswe/example.py
@@ -1 +1 @@
-    return get_client(url=langgraph_url())
+    return get_client()
@@ -10 +10,2 @@
-client = get_client(url=LANGGRAPH_URL)
+client = get_client()
+other = get_client()
@@ -20 +21 @@
-client = get_client(url=LANGGRAPH_URL)
+client = get_client(headers=headers)
"""
        self.assertEqual(
            violations(diff.splitlines()),
            [f"openswe/example.py:{line}: {REASON}" for line in (11, 21)],
        )

    def test_allows_sdk_imports_that_are_not_the_client(self):
        diff = """diff --git a/openswe/example.py b/openswe/example.py
--- a/openswe/example.py
+++ b/openswe/example.py
@@ -0,0 +1,3 @@
+from langgraph_sdk.errors import NotFoundError
+from langgraph_sdk.schema import Thread
+from langgraph_sdk import Auth
"""
        self.assertEqual(violations(diff.splitlines()), [])

    def test_reports_new_files(self):
        diff = """diff --git a/openswe/new.py b/openswe/new.py
--- /dev/null
+++ b/openswe/new.py
@@ -0,0 +1 @@
+client = langgraph_client()
"""
        self.assertEqual(violations(diff.splitlines()), [f"openswe/new.py:1: {REASON}"])
