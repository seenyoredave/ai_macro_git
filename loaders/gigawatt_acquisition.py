"""Acquire the publisher's complete versioned data-center CSV.

The original source export and the effective, identity-corrected compatibility
CSV are separate. Local identity evidence is not overwritten by a bulk refresh.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd
import requests

from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_bundle

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://pub-f870d3776f47481494c1c9936733d6c1.r2.dev/v1/downloads/"
MANIFEST_URL = BASE + "manifest.json"
RAW_DIR = ROOT / "data/infrastructure/raw/gigawattmap"
RAW_PATH = RAW_DIR / "publisher_datacenters.csv"
EFFECTIVE_PATH = RAW_DIR / "datacenters.csv"
STATE_PATH = RAW_DIR / "source_state.json"
VERIFIED_PATH = ROOT / "data/infrastructure/derived/gigawatt_verified_us_projects.csv"
REQUIRED = {"id", "name", "lon", "lat", "announced_date", "confidence", "country", "region", "status", "source_url", "sources", "mw_source", "est_mw_low", "est_mw_mid", "est_mw_high", "notes", "operator_id", "tenant", "rfs_date"}
VERIFIED_COLUMNS = ["id", "name", "lon", "lat", "announced_date", "rfs_date", "status", "confidence", "country", "region", "operator_id", "tenant", "source_url", "sources", "mw_source", "est_mw_low", "est_mw_mid", "est_mw_high", "notes"]
# One-time migration anchors for the existing owner-corrected snapshot. These
# are source identity/provenance, not hardcoded live observations. The existing
# values of the corrected fields are read from the retained file at migration.
LEGACY_CORRECTED_SHA = "ad5e843b96a7667bd3851072daf8c870e1cf068a2b6cf5609792a20ad2d2a28a"
LEGACY_PUBLISHER_SHA = "756508a42799f59c0b8d62797b3c1000895cbfa9664c40243522d80a27120b9a"


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _csv(data: bytes) -> pd.DataFrame:
    frame = pd.read_csv(BytesIO(data), dtype=str, keep_default_na=False)
    missing = REQUIRED - set(frame.columns)
    if missing or frame.empty:
        raise ValueError(f"Gigawatt CSV missing required fields or rows: {sorted(missing)}")
    if frame["id"].str.strip().eq("").any() or frame["id"].duplicated().any():
        raise ValueError("Gigawatt CSV contains missing or duplicate source IDs")
    for name, lo, hi in (("lat", -90, 90), ("lon", -180, 180)):
        values = pd.to_numeric(frame[name], errors="coerce")
        if values.isna().any() or not values.between(lo, hi).all():
            raise ValueError(f"Gigawatt CSV contains invalid {name} coordinates")
    for name in ("est_mw_low", "est_mw_mid", "est_mw_high"):
        values = pd.to_numeric(frame[name], errors="coerce")
        if (frame[name].str.strip().ne("") & (values.isna() | values.lt(0) | values.eq(float("inf")))).any():
            raise ValueError(f"Gigawatt CSV contains invalid {name} values")
    estimates = frame[["est_mw_low", "est_mw_mid", "est_mw_high"]].apply(pd.to_numeric, errors="coerce")
    if ((estimates.est_mw_low > estimates.est_mw_mid) | (estimates.est_mw_mid > estimates.est_mw_high) | (estimates.est_mw_low > estimates.est_mw_high)).any():
        raise ValueError("Gigawatt CSV has unordered capacity estimate bounds")
    if not (frame["country"].eq("US") & frame["confidence"].eq("verified")).any():
        raise ValueError("Gigawatt CSV contains no verified US projects")
    return frame


def _artifact(payload: dict) -> dict:
    entry = payload["artifacts"]["datacenters.csv"]
    if entry["filename"] != "datacenters.csv" or entry["license"] != "ODbL-1.0" or not entry.get("attribution"):
        raise ValueError("Gigawatt publisher artifact identity or license changed")
    digest = entry.get("sha256", "")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Gigawatt manifest has no valid SHA-256")
    url = urlsplit(entry["r2_url"])
    if url.scheme != "https" or url.netloc != urlsplit(BASE).netloc or url.path != "/v1/downloads/datacenters.csv" or url.query or url.fragment:
        raise ValueError("Gigawatt download URL outside the publisher bulk export")
    if type(entry["feature_count"]) is not int or entry["feature_count"] <= 0 or type(entry["size_bytes"]) is not int or not 0 < entry["size_bytes"] <= 100 * 1024 * 1024:
        raise ValueError("Gigawatt manifest has invalid artifact dimensions")
    published = pd.Timestamp(entry["uploaded_at"])
    if pd.isna(published) or published.tzinfo is None:
        raise ValueError("Gigawatt manifest has no valid publication time")
    return dict(entry)


def _legacy_corrections(legacy: bytes, publisher_digest: str) -> dict:
    digest = _digest(legacy)
    if digest == publisher_digest:
        return {"aliases": [], "fields": []}
    if digest != LEGACY_CORRECTED_SHA:
        raise ValueError("Gigawatt legacy snapshot contains unclassified local changes; refusing to overwrite it")
    frame = _csv(legacy).set_index("id")
    canonical = frame.loc["meta-hyperion-la"]
    # The April publisher snapshot contained two records of the same project.
    # Preserve the prior identity correction instead of restoring duplicate MW.
    return {
        "aliases": [{"duplicate_id": "meta-richland-parish", "canonical_id": "meta-hyperion-la",
                     "identity": {field: str(canonical[field]) for field in ("country", "region", "operator_id")},
                     "evidence_url": str(canonical["source_url"]), "evidence_note": str(canonical["notes"])}],
        "fields": [{"id": "meta-hyperion-la", "field": field, "publisher_value": original,
                    "corrected_value": str(canonical[field]), "evidence_url": str(canonical["source_url"])}
                   for field, original in (("name", "Meta Hyperion"), ("notes", "5GW Richland Parish Louisiana campus"),
                                           ("source_url", "https://en.wikipedia.org/wiki/Meta_Platforms"))],
        "migration_legacy_sha256": digest, "migration_publisher_sha256": LEGACY_PUBLISHER_SHA,
    }


def _effective(frame: pd.DataFrame, corrections: dict) -> pd.DataFrame:
    effective = frame.set_index("id", drop=False).copy()
    for alias in corrections.get("aliases", []):
        duplicate, canonical = alias["duplicate_id"], alias["canonical_id"]
        if duplicate not in effective.index:
            continue
        if canonical not in effective.index:
            raise ValueError("Gigawatt corrected duplicate is present without its canonical project")
        for identifier in (duplicate, canonical):
            if any(effective.at[identifier, field] != value for field, value in alias["identity"].items()):
                raise ValueError("Gigawatt corrected project identity changed; retained inventory preserved")
        effective = effective.drop(index=duplicate)
    for correction in corrections.get("fields", []):
        identifier, field = correction["id"], correction["field"]
        # Retain local evidence when the publisher still carries the corrected
        # old claim; do not mask a genuinely new publisher field value.
        if identifier in effective.index and effective.at[identifier, field] == correction["publisher_value"]:
            effective.at[identifier, field] = correction["corrected_value"]
    return effective.reset_index(drop=True)


def _read(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def refresh_gigawatt() -> dict:
    if not repository_writes_enabled():
        return {"source_mode": "read_only", "error": "Gigawatt acquisition requires an authorized runtime"}
    try:
        response = requests.get(MANIFEST_URL, timeout=30, headers={"Accept": "application/json"})
        response.raise_for_status()
        artifact = _artifact(response.json())
        prior = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
        raw, active, verified = _read(RAW_PATH), _read(EFFECTIVE_PATH), _read(VERIFIED_PATH)
        if prior:
            if prior.get("schema_version") != 1 or not isinstance(prior.get("corrections"), dict):
                raise ValueError("Gigawatt retained acquisition state is invalid")
            if pd.Timestamp(artifact["uploaded_at"]) < pd.Timestamp(prior["artifact"]["uploaded_at"]):
                raise ValueError("Gigawatt publisher manifest is older than the retained release")
            if active is not None and _digest(active) != prior.get("effective_sha256"):
                raise ValueError("Gigawatt effective inventory has unclassified local edits")
        raw_matches = raw is not None and len(raw) == artifact["size_bytes"] and _digest(raw) == artifact["sha256"]
        if prior and raw_matches and active is not None and verified is not None and _digest(verified) == prior.get("verified_sha256") and prior["artifact"] == artifact:
            return {"source_mode": "live_refresh", "status": "unchanged", "publisher_rows": artifact["feature_count"],
                    "effective_rows": prior["effective_rows"], "publisher_uploaded_at": artifact["uploaded_at"], "error": ""}
        if not raw_matches:
            result = requests.get(artifact["r2_url"], timeout=60, headers={"Accept": "text/csv"})
            result.raise_for_status()
            candidate = result.content
        else:
            candidate = raw
        if len(candidate) != artifact["size_bytes"] or _digest(candidate) != artifact["sha256"]:
            raise ValueError("Gigawatt bulk export does not match publisher checksum and size")
        frame = _csv(candidate)
        if len(frame) != artifact["feature_count"]:
            raise ValueError("Gigawatt bulk export does not match publisher row count")
        corrections = prior["corrections"] if prior else _legacy_corrections(active, artifact["sha256"]) if active is not None else {"aliases": [], "fields": []}
        effective = _effective(frame, corrections)
        # The exact legacy corrected file already contains the effective data
        # for the original release; retain its bytes and registry fingerprint.
        if not prior and active is not None and _digest(active) == LEGACY_CORRECTED_SHA and artifact["sha256"] == LEGACY_PUBLISHER_SHA:
            effective_bytes = active
            verified_bytes = verified if verified is not None else effective.loc[effective.country.eq("US") & effective.confidence.eq("verified"), VERIFIED_COLUMNS].to_csv(index=False).encode()
            # The real captured pair was compared with the legacy corrected data.
            # Verify numeric equivalence to account for harmless CSV precision.
            old = pd.read_csv(BytesIO(active)).set_index("id").sort_index()
            new = pd.read_csv(BytesIO(effective.to_csv(index=False).encode())).set_index("id").sort_index()
            pd.testing.assert_frame_equal(old, new, check_dtype=False)
            check_verified = effective.loc[effective.country.eq("US") & effective.confidence.eq("verified"), VERIFIED_COLUMNS]
            if verified is not None:
                pd.testing.assert_frame_equal(pd.read_csv(BytesIO(verified)).set_index("id").sort_index(), pd.read_csv(BytesIO(check_verified.to_csv(index=False).encode())).set_index("id").sort_index(), check_dtype=False)
        else:
            effective_bytes = effective.to_csv(index=False).encode("utf-8")
            verified_bytes = effective.loc[effective.country.eq("US") & effective.confidence.eq("verified"), VERIFIED_COLUMNS].to_csv(index=False).encode("utf-8")
        state = {"schema_version": 1, "artifact": artifact, "corrections": corrections,
                 "effective_rows": len(effective), "effective_sha256": _digest(effective_bytes), "verified_sha256": _digest(verified_bytes),
                 "retrieved_at_utc": datetime.now(timezone.utc).isoformat()}
        payloads = {RAW_PATH: candidate, EFFECTIVE_PATH: effective_bytes, VERIFIED_PATH: verified_bytes,
                    STATE_PATH: (json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")}
        if raw is not None and not raw_matches:
            payloads[RAW_DIR / "archive" / f"publisher_{_digest(raw)}.csv"] = raw
        if not prior and active is not None and active != candidate:
            payloads[RAW_DIR / "archive" / f"legacy_{_digest(active)}.csv"] = active
        atomic_write_bundle(payloads, transaction_key=STATE_PATH)
        return {"source_mode": "live_refresh", "status": "updated", "publisher_rows": len(frame), "effective_rows": len(effective),
                "publisher_uploaded_at": artifact["uploaded_at"], "error": ""}
    except Exception as exc:
        return {"source_mode": "retained_fallback", "error": f"{type(exc).__name__}: {exc}"}
