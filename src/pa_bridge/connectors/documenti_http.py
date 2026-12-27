"""The customer's tax documents (CU, 730) as PDF, read into JSON.

Same SPID access and signed API as the cassetto connector; then:
  GET {api}/documenti               -> list: id, tipo, anno, titolo, pdf
  GET {api}/documenti/{id}.pdf      -> the PDF, signed like any API call

Every PDF is parsed by position (pdf_docs.py). A PDF that can't be read is
listed under `non_letti` and makes its year incomplete; it never becomes zero.
A PDF that belongs to someone else is left out with a warning.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .. import pdf_docs
from ..envelope import SchemaDrift
from .cassetto_http import CassettoHttpConnector, _Run


class DocumentiHttpConnector(CassettoHttpConnector):
    name = "documenti-http"
    source_id = "demo.portale-fiscale.documenti"

    def collect(self, run: _Run) -> tuple[dict[str, Any], list[str]]:
        r = self.signed(run, lambda api: f"{api}/documenti")
        try:
            listing = r.json()["items"]
            metas = [{k: m[k] for k in ("id", "tipo", "anno", "titolo", "pdf")} for m in listing]
        except (ValueError, KeyError, TypeError) as e:
            raise SchemaDrift(f"document list: unexpected body ({type(e).__name__}: {e})") from e

        docs: list[dict[str, Any]] = []
        hashes: list[str] = []
        warnings = run.warnings
        for meta in metas:
            pdf = self.signed(run, lambda _api, m=meta: m["pdf"])
            if not pdf.content.startswith(b"%PDF"):
                raise SchemaDrift(f"{meta['id']}: not a PDF (content-type {pdf.headers.get('content-type')})")
            sha = hashlib.sha256(pdf.content).hexdigest()
            hashes.append(sha)
            try:
                parsed = pdf_docs.parse(pdf.content, run.cf)
            except pdf_docs.DocumentError as e:
                if e.reason == "other_person":
                    warnings.append(f"{meta['id']}: left out, {e}")
                    continue
                raise SchemaDrift(f"{meta['id']}: {e}", reason=e.reason) from e
            docs.append(parsed | {"id": meta["id"], "anno": meta["anno"], "titolo": meta["titolo"], "sha256": sha})

        summary, more = pdf_docs.summarize(docs)
        run.prov.url = f"{run.base}{run.sess.api}/documenti"
        run.prov.record_raw("\n".join(hashes))
        return {"documenti": docs, "riepilogo": summary, "count": len(docs)}, warnings + more
