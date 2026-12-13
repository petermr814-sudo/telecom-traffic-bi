# -*- coding: utf-8 -*-
"""HBase REST 数据访问层（读写 telco:* 分布式列式表）。"""
import base64
import json
import os
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import requests

HBASE_REST = os.environ.get("HBASE_REST_URL", "http://127.0.0.1:8085")


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _decode_row(item: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    rk = base64.b64decode(item["key"]).decode("utf-8")
    cols: Dict[str, str] = {}
    for cell in item.get("Cell", []):
        col_full = base64.b64decode(cell["column"]).decode("utf-8")
        val = base64.b64decode(cell["$"]).decode("utf-8")
        cols[col_full.split(":", 1)[-1]] = val
    return rk, cols


class HBaseStore:
    def __init__(self, base_url: str = HBASE_REST):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    def get_row(self, table: str, rowkey: str) -> Optional[Dict[str, str]]:
        enc_rk = urllib.parse.quote(rowkey, safe="")
        resp = self.session.get(f"{self.base_url}/{table}/{enc_rk}", timeout=15)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        rows = resp.json().get("Row", [])
        if not rows:
            return None
        _, cols = _decode_row(rows[0])
        return cols

    def get_json(self, table: str, rowkey: str) -> Any:
        cols = self.get_row(table, rowkey)
        if not cols or "json" not in cols:
            return None
        return json.loads(cols["json"])

    def scan_table(self, table: str, prefix: str = "") -> List[Tuple[str, Dict[str, str]]]:
        pattern = f"{urllib.parse.quote(prefix, safe='')}*" if prefix else "*"
        resp = self.session.get(f"{self.base_url}/{table}/{pattern}", timeout=25)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
        return [_decode_row(item) for item in data.get("Row", [])]

    def put_row(self, table: str, rowkey: str, cols: Dict[str, str]) -> None:
        payload = {
            "Row": [
                {
                    "key": _b64(rowkey),
                    "Cell": [{"column": _b64(f"cf:{k}"), "$": _b64(str(v))} for k, v in cols.items()],
                }
            ]
        }
        resp = self.session.put(f"{self.base_url}/{table}/fakerow", json=payload, timeout=15)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"HBase PUT {table}/{rowkey} failed: {resp.status_code} {resp.text[:200]}")

    def list_tables(self) -> List[str]:
        resp = self.session.get(f"{self.base_url}/", headers={"Accept": "text/plain"}, timeout=10)
        if resp.status_code != 200:
            return []
        return [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
