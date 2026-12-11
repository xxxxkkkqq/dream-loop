"""Phase 4 reusable library checks."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.workbench.library import LibraryService
from dreamloop.workbench.persistence import WorkbenchStore
from dreamloop.workbench.api import ReadOnlyWorkbenchAPI


def main():
    with tempfile.TemporaryDirectory() as td:
        store = WorkbenchStore(os.path.join(td, "state.sqlite"), os.path.join(td, "blobs"))
        library = LibraryService(store, active_cap=1)
        active = library.admit(kind="code", name="add", summary="add integers",
                               signature="add(a,b)", language="python", body="def add(a,b): return a+b",
                               manifest="{}", test="assert add(1,2)==3", task_id="t1",
                               run_id="r1", node_id="n1", independent_tests=2,
                               success_rate=0.9)
        assert active.status == "active"
        quarantined = library.admit(kind="code", name="bad", summary="bad item",
                                    signature="bad()", language="python", body="def bad(): pass",
                                    manifest="{}", independent_tests=0)
        assert quarantined.status == "quarantined"
        assert library.body(active.item_id).startswith("def add")
        assert library.search("add integers", language="python")[0]["item_id"] == active.item_id
        library.record_use(active.item_id, "attached", task_id="t2", score_delta=.2)
        library.record_use(active.item_id, "accepted", task_id="t2", score_delta=.3)
        utility = library.recompute_utility()[active.item_id]
        assert utility > 0
        replacement = library.admit(kind="code", name="add_v2", summary="better add",
                                     signature="add(a,b)", language="python", body="def add(a,b): return a+b",
                                     manifest="{}", independent_tests=2, success_rate=1.0,
                                     previous_success_rate=.9)
        assert replacement.status == "active"
        assert library.consolidate(active.item_id, replacement.item_id,
                                   replay_passed=True, acceptance_not_lower=True,
                                   strict_improvement=True)
        assert library.get(active.item_id).status == "superseded"
        assert library.gc(cap=1) == []
        api = ReadOnlyWorkbenchAPI(store, library)
        captured = {}
        def start_response(status, headers): captured["status"] = status
        body = b"".join(api({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/library/search",
                              "QUERY_STRING": "q=better+add&limit=5"}, start_response))
        assert captured["status"] == "200 OK" and b"item_id" in body
        body = b"".join(api({"REQUEST_METHOD": "GET", "PATH_INFO": f"/api/library/items/{replacement.item_id}/body",
                              "QUERY_STRING": ""}, start_response))
        assert b"def add" in body
    print("library self-test OK")


if __name__ == "__main__":
    main()
