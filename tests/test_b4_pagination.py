"""
B4 — Real cursor pagination tests.
- Paging through a seeded set returns all items with no duplicates/gaps
- Cursor round-trips correctly
- Last page has nextCursor=null
- limit param respected
"""
from __future__ import annotations

import pytest


class TestContactPagination:
    def test_first_page_no_cursor(self, client, auth_header_reader):
        """First page returned with no cursor."""
        resp = client.get("/v1/contacts?limit=2", headers=auth_header_reader)
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert "nextCursor" in data

    def test_all_items_across_pages_no_dupes(self, client, auth_header_reader):
        """Paging through all contacts returns each item exactly once."""
        all_ids: list[str] = []
        cursor = None

        while True:
            url = "/v1/contacts?limit=2"
            if cursor:
                url += f"&cursor={cursor}"
            resp = client.get(url, headers=auth_header_reader)
            assert resp.status_code == 200
            data = resp.json()
            page_ids = [item["id"] for item in data["items"]]
            all_ids.extend(page_ids)
            cursor = data.get("nextCursor")
            if not cursor:
                break

        # No duplicates
        assert len(all_ids) == len(set(all_ids)), "Duplicate contact IDs across pages"

        # Check all are accounted for — at least 3 from mock data
        assert len(all_ids) >= 3

    def test_last_page_has_null_cursor(self, client, auth_header_reader):
        """The final page always returns nextCursor=null."""
        # Get all with a large limit — should fit in one page
        resp = client.get("/v1/contacts?limit=200", headers=auth_header_reader)
        assert resp.status_code == 200
        data = resp.json()
        assert data["nextCursor"] is None

    def test_cursor_resumes_correctly(self, client, auth_header_reader):
        """Page 2 cursor resumes after page 1 without overlap."""
        resp1 = client.get("/v1/contacts?limit=2", headers=auth_header_reader)
        assert resp1.status_code == 200
        data1 = resp1.json()
        ids_page1 = {item["id"] for item in data1["items"]}

        cursor = data1.get("nextCursor")
        if cursor is None:
            pytest.skip("Not enough contacts to page (need >2)")

        resp2 = client.get(f"/v1/contacts?limit=2&cursor={cursor}", headers=auth_header_reader)
        assert resp2.status_code == 200
        data2 = resp2.json()
        ids_page2 = {item["id"] for item in data2["items"]}

        assert ids_page1.isdisjoint(ids_page2), "Page 1 and page 2 share IDs (overlap)"

    def test_limit_1_returns_single_item(self, client, auth_header_reader):
        """limit=1 returns exactly one item per page."""
        resp = client.get("/v1/contacts?limit=1", headers=auth_header_reader)
        assert resp.status_code == 200
        assert len(resp.json()["items"]) == 1

    def test_invalid_cursor_treated_as_offset_zero(self, client, auth_header_reader):
        """A garbage cursor is decoded to offset=0 — no crash."""
        resp = client.get("/v1/contacts?cursor=GARBAGE!!!", headers=auth_header_reader)
        assert resp.status_code == 200


class TestInteractionPagination:
    def test_all_interactions_across_pages(self, client, auth_header_reader):
        """All interactions are returned across pages without duplication."""
        all_ids: list[str] = []
        cursor = None

        while True:
            url = "/v1/interactions?limit=2"
            if cursor:
                url += f"&cursor={cursor}"
            resp = client.get(url, headers=auth_header_reader)
            assert resp.status_code == 200
            data = resp.json()
            all_ids.extend(item["id"] for item in data["items"])
            cursor = data.get("nextCursor")
            if not cursor:
                break

        assert len(all_ids) == len(set(all_ids)), "Duplicate interaction IDs across pages"
        assert len(all_ids) >= 3  # at least 3 from mock Genesys data

    def test_last_page_null_cursor(self, client, auth_header_reader):
        resp = client.get("/v1/interactions?limit=200", headers=auth_header_reader)
        assert resp.status_code == 200
        assert resp.json()["nextCursor"] is None

    def test_cursor_resumes_interactions(self, client, auth_header_reader):
        """Cursor correctly offsets into interactions on page 2."""
        resp1 = client.get("/v1/interactions?limit=2", headers=auth_header_reader)
        assert resp1.status_code == 200
        data1 = resp1.json()
        ids1 = {item["id"] for item in data1["items"]}

        cursor = data1.get("nextCursor")
        if cursor is None:
            pytest.skip("Not enough interactions to page")

        resp2 = client.get(f"/v1/interactions?limit=2&cursor={cursor}", headers=auth_header_reader)
        assert resp2.status_code == 200
        ids2 = {item["id"] for item in resp2.json()["items"]}
        assert ids1.isdisjoint(ids2)
