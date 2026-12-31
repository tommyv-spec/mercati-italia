#!/usr/bin/env python3
"""Deterministic browser collector for vintagery.it (Playwright / Chrome CDP).

Replaces `claude -p --chrome` ($0 LLM tokens, no extension disconnects, no sleeping-tab kills).
Loads https://vintagery.it/ in Chrome (attaching via CDP if --cdp-url / VINTAGERY_CDP_URL is
provided and reachable, otherwise launching a dedicated persistent Chrome profile so
localStorage progress survives retries), runs plan.js + ops/vintagery/collect.js, polls
window.__vgState, and writes the resulting schema-2 JSON payload directly to --out.

Never attempts to bypass a Vercel Security Checkpoint / anti-bot challenge: if blocked,
logs BLOCKED and exits with code 2.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

TARGET_URL = "https://vintagery.it/"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def cdp_reachable(cdp_url: str, timeout: float = 3.0) -> bool:
    try:
        with urlopen(cdp_url.rstrip("/") + "/json/version", timeout=timeout) as resp:
            return resp.status == 200
    except OSError:
        return False


def parse_plan_day(plan_text: str) -> str:
    prefix = "window.__vgPlan ="
    idx = plan_text.find(prefix)
    if idx < 0:
        raise ValueError("plan.js does not define window.__vgPlan")
    raw = plan_text[idx + len(prefix):].strip().rstrip(";").strip()
    data = json.loads(raw)
    day = str(data.get("day") or "").strip()
    if not day:
        raise ValueError("window.__vgPlan missing day")
    return day


def is_checkpoint(title: str, body_sample: str, status: int | None) -> bool:
    if status == 429:
        return True
    haystack = f"{title}\n{body_sample}"
    return "Security Checkpoint" in haystack or "Vercel Security Checkpoint" in haystack


def extract_payload_with_retry(page, day: str, downloads: list, tmp_download: Path, retries: int = 5) -> dict:
    """Extract schema-2 JSON payload via window.__vgPayload, Playwright download, or localStorage retry."""
    storage_key = f"vg_daily_{day}"
    last_error = "no payload source available"

    for attempt in range(1, retries + 1):
        # Tier 1: Direct in-memory payload set by collect.js
        try:
            raw_payload = page.evaluate("() => window.__vgPayload || null")
            if isinstance(raw_payload, str) and raw_payload.strip():
                parsed = json.loads(raw_payload)
                if validate_daily_payload(parsed):
                    return parsed
        except (PlaywrightError, ValueError) as exc:
            last_error = f"window.__vgPayload attempt {attempt}: {exc}"

        # Tier 2: Direct localStorage + window.__vgListing extraction with retry
        try:
            bundle = page.evaluate(
                """(key) => {
                    const raw = localStorage.getItem(key);
                    const listing = Array.isArray(window.__vgListing) ? window.__vgListing : [];
                    return { raw, listing };
                }""",
                storage_key,
            )
            raw_cards = bundle.get("raw") if isinstance(bundle, dict) else None
            listing = bundle.get("listing") if isinstance(bundle, dict) else []
            if isinstance(raw_cards, str) and raw_cards.strip() and listing:
                cards = json.loads(raw_cards)
                candidate = {
                    "schema": 2,
                    "mode": "daily",
                    "listing_day": day,
                    "listing": listing,
                    "cards": cards,
                }
                if validate_daily_payload(candidate):
                    return candidate
            last_error = (
                f"localStorage attempt {attempt}: raw_len={len(raw_cards or '')}, "
                f"listing_len={len(listing or [])}"
            )
        except (PlaywrightError, ValueError) as exc:
            last_error = f"localStorage attempt {attempt}: {exc}"

        # Tier 3: Captured browser download fallback
        if downloads:
            try:
                downloads[-1].save_as(str(tmp_download))
                parsed = json.loads(tmp_download.read_text(encoding="utf-8"))
                if validate_daily_payload(parsed):
                    return parsed
            except (PlaywrightError, OSError, ValueError) as exc:
                last_error = f"download file attempt {attempt}: {exc}"

        if attempt < retries:
            time.sleep(min(2 * attempt, 5))

    raise RuntimeError(f"Failed to extract daily payload after {retries} attempts: {last_error}")


def validate_daily_payload(data: object) -> bool:
    return (
        isinstance(data, dict)
        and data.get("schema") == 2
        and data.get("mode") == "daily"
        and isinstance(data.get("listing_day"), str)
        and bool(data.get("listing_day"))
        and isinstance(data.get("listing"), list)
        and len(data["listing"]) > 0
        and isinstance(data.get("cards"), dict)
    )


def run_collector(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan).resolve()
    collect_path = Path(args.collect).resolve()
    out_path = Path(args.out).resolve()
    profile_dir = Path(args.profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    plan_text = plan_path.read_text(encoding="utf-8")
    collect_text = collect_path.read_text(encoding="utf-8")
    day = parse_plan_day(plan_text)

    cdp_url = (args.cdp_url or os.environ.get("VINTAGERY_CDP_URL") or "").strip()
    deadline = time.monotonic() + max(args.timeout_minutes, 1) * 60.0

    downloads = []
    tmp_download = out_path.with_suffix(".download.tmp")
    tmp_download.unlink(missing_ok=True)

    with sync_playwright() as p:
        browser = None
        context = None
        page = None
        attached_cdp = False
        try:
            if cdp_url and cdp_reachable(cdp_url):
                log(f"attaching to existing Chrome via CDP: {cdp_url}")
                browser = p.chromium.connect_over_cdp(cdp_url)
                context = browser.contexts[0] if browser.contexts else browser.new_context(
                    accept_downloads=True, locale="it-IT"
                )
                page = context.new_page()
                attached_cdp = True
            else:
                if cdp_url:
                    log(f"CDP {cdp_url} not reachable; launching persistent Chrome profile")
                launch_args = [
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-backgrounding-occluded-windows",
                ]
                try:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel="chrome",
                        headless=not args.headed,
                        accept_downloads=True,
                        locale="it-IT",
                        args=launch_args,
                    )
                    log(f"launched Chrome persistent context (headless={not args.headed})")
                except PlaywrightError as exc:
                    log(f"system Chrome launch failed ({exc}); falling back to bundled Chromium")
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        headless=not args.headed,
                        accept_downloads=True,
                        locale="it-IT",
                        args=launch_args,
                    )
                page = context.pages[0] if context.pages else context.new_page()

            page.on("download", lambda dl: downloads.append(dl))

            resp = page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)
            status = resp.status if resp else None
            title = page.title()
            body_sample = (page.evaluate("() => (document.body?.innerText || '').slice(0, 600)") or "")
            if is_checkpoint(title, body_sample, status):
                log(f"BLOCKED: Vercel Security Checkpoint (http={status}, title={title!r})")
                return EXIT_BLOCKED

            log(f"loaded {TARGET_URL} (http={status}, title={title!r})")
            page.add_script_tag(content=plan_text)
            page.add_script_tag(content=collect_text)
            log("collector started")

            last_report_at = time.monotonic()
            last_done = -1
            state = None
            while time.monotonic() < deadline:
                state = page.evaluate("() => window.__vgState || null")
                if not isinstance(state, dict):
                    time.sleep(2)
                    continue
                done = int(state.get("done") or 0)
                total = int(state.get("total") or 0)
                running = bool(state.get("running"))
                last_msg = str(state.get("last") or "")
                now = time.monotonic()
                if done != last_done and (done == total or done % 10 == 0 or now - last_report_at >= 30):
                    log(
                        f"progress: done={done}/{total} missing={state.get('missing', 0)} "
                        f"errors={state.get('errors', 0)} blocked={state.get('blocked', 0)} last={last_msg}"
                    )
                    last_done = done
                    last_report_at = now
                if not running:
                    break
                time.sleep(5)
            else:
                log(f"FAILED: collector timed out after {args.timeout_minutes} minutes (last={state})")
                return EXIT_ERROR

            last_msg = str((state or {}).get("last") or "")
            if last_msg.startswith("stopped"):
                log(f"BLOCKED: {last_msg}")
                return EXIT_BLOCKED
            if last_msg != "finished":
                log(f"FAILED: unexpected collector end state: {state}")
                return EXIT_ERROR

            payload = extract_payload_with_retry(page, day, downloads, tmp_download)
            tmp_out = out_path.with_suffix(".json.tmp")
            tmp_out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")
            os.replace(tmp_out, out_path)
            log(
                f"DONE {len(payload['cards'])} listing={len(payload['listing'])} "
                f"missing={state.get('missing', 0)} errors={state.get('errors', 0)} "
                f"blocked={state.get('blocked', 0)} out={out_path}"
            )
            return EXIT_OK
        finally:
            tmp_download.unlink(missing_ok=True)
            if attached_cdp:
                if page:
                    try:
                        page.close()
                    except PlaywrightError:
                        pass
                if browser:
                    try:
                        browser.close()
                    except PlaywrightError:
                        pass
            elif context:
                for p_open in list(context.pages):
                    try:
                        p_open.close()
                    except PlaywrightError:
                        pass
                try:
                    context.close()
                except PlaywrightError:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic Playwright/CDP collector for vintagery.it")
    parser.add_argument("--plan", required=True, help="Path to plan.js generated by backend/vintagery_source.py --plan")
    parser.add_argument(
        "--collect",
        default=str(Path(__file__).resolve().with_name("collect.js")),
        help="Path to ops/vintagery/collect.js",
    )
    parser.add_argument("--out", required=True, help="Output path for vintagery_cards_<day>.json")
    parser.add_argument(
        "--profile-dir",
        default=str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "mercati-italia" / "vintagery" / "chrome-profile"),
        help="Persistent Chrome user-data-dir for localStorage resume",
    )
    parser.add_argument("--cdp-url", default="", help="Optional existing Chrome CDP URL (e.g. http://127.0.0.1:9222)")
    parser.add_argument("--timeout-minutes", type=int, default=50, help="Max collector runtime in minutes")
    parser.add_argument("--headed", action="store_true", help="Run Chrome visibly instead of headless")
    args = parser.parse_args(argv)
    try:
        return run_collector(args)
    except Exception as exc:
        log(f"FAILED: {exc}")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
