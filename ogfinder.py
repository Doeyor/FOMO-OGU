"""OG handle finder - baseline.

Checks whether short / desirable handles already have a public profile on a
target app. Read-only: it only issues unauthenticated GETs against a public
endpoint and never registers, claims, or logs in to anything.

Pipeline:  candidates -> validate -> rate-limited probe -> classify -> results

Adding another app means adding one Target to TARGETS (URL template, handle
rules, and a classify function that maps a response to a Verdict).
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import re
import string
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import Callable, Iterable, Iterator

try:  # Verify TLS with the OS trust store when available (needed behind
    import truststore  # corporate TLS inspection on Windows). Optional.

    truststore.inject_into_ssl()
except ImportError:
    pass

USER_AGENT = "og-finder-baseline/0.1"

TAKEN = "taken"
AVAILABLE = "available"  # no public profile found - see README caveats
UNKNOWN = "unknown"  # rate limited, error, or a response we don't recognise
RETRY = "retry"  # transient; probe again after backing off


# --------------------------------------------------------------------------
# Targets
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Response:
    status: int
    headers: Message
    error: str | None = None


@dataclass(frozen=True)
class Target:
    name: str
    url: Callable[[str], str]
    handle_pattern: re.Pattern[str]
    classify: Callable[[Response], str]
    known_taken: str  # control handle used by the calibration check


def _fomo_classify(resp: Response) -> str:
    """fomo.family renders a share card per profile.

    Existing handle  -> 200 image/png (the rendered 1200x630 card)
    No such profile  -> redirect to the generic https://fomo.family/images/og-image.png
    """
    if resp.error or resp.status == 429 or resp.status >= 500:
        return RETRY
    if resp.status == 200 and resp.headers.get_content_type().startswith("image/"):
        return TAKEN
    if resp.status in (301, 302, 303, 307, 308):
        if resp.headers.get("Location", "").endswith("/images/og-image.png"):
            return AVAILABLE
    return UNKNOWN


TARGETS = {
    "fomo": Target(
        name="fomo",
        url=lambda h: f"https://image-renderer.fomo.cloud/og/profile/{h}/card.png",
        # Fomo's rules: 4-25 characters; letters, numbers and underscores.
        # Candidates are lowercased before this check.
        handle_pattern=re.compile(r"^[a-z0-9_]{4,25}$"),
        classify=_fomo_classify,
        known_taken="spyzer",
    ),
}


# --------------------------------------------------------------------------
# Candidate generation
# --------------------------------------------------------------------------

PATTERN_CLASSES = {
    "L": string.ascii_lowercase,  # letter
    "D": string.digits,  # digit
    "C": "bcdfghjklmnpqrstvwxyz",  # consonant
    "V": "aeiou",  # vowel
    "A": string.ascii_lowercase + string.digits,  # alphanumeric
}


def from_pattern(pattern: str) -> Iterator[str]:
    """'CVC' -> bab, bac, ... ; any other character is used literally."""
    pools = [PATTERN_CLASSES.get(ch, ch) for ch in pattern]
    for combo in itertools.product(*pools):
        yield "".join(combo)


def from_wordlist(path: Path) -> Iterator[str]:
    with path.open(encoding="utf-8") as f:
        for line in f:
            word = line.strip()
            if word and not word.startswith("#"):
                yield word


def clean(candidates: Iterable[str], target: Target, skip: set[str]) -> Iterator[str]:
    seen = set(skip)
    for raw in candidates:
        handle = raw.strip().lstrip("@").lower()
        if handle in seen or not target.handle_pattern.match(handle):
            continue
        seen.add(handle)
        yield handle


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # surface 3xx as HTTPError
        return None


class Throttle:
    """Spaces requests evenly across all workers and supports a shared pause."""

    def __init__(self, rate_per_sec: float):
        self._interval = 1.0 / rate_per_sec
        self._lock = threading.Lock()
        self._next = time.monotonic()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._interval
        time.sleep(max(0.0, slot - now))

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


class Checker:
    def __init__(self, target: Target, rate: float, timeout: float, retries: int):
        self.target = target
        self.throttle = Throttle(rate)
        self.timeout = timeout
        self.retries = retries
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _fetch(self, handle: str) -> Response:
        req = urllib.request.Request(
            self.target.url(handle), headers={"User-Agent": USER_AGENT, "Accept": "*/*"}
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                return Response(r.status, r.headers)  # body deliberately not read
        except urllib.error.HTTPError as e:
            with e:
                return Response(e.code, e.headers)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return Response(0, Message(), error=repr(e))

    def check(self, handle: str) -> dict:
        resp = Response(0, Message(), error="not attempted")
        for attempt in range(self.retries + 1):
            self.throttle.wait()
            resp = self._fetch(handle)
            verdict = self.target.classify(resp)
            if verdict != RETRY:
                break
            # Back off for everyone, not just this worker.
            retry_after = resp.headers.get("Retry-After", "")
            delay = float(retry_after) if retry_after.isdigit() else 2.0 * 2**attempt
            self.throttle.pause(min(delay, 120) + random.uniform(0, 1))
        else:
            verdict = UNKNOWN
        return {
            "handle": handle,
            "verdict": verdict,
            "status": resp.status,
            "detail": resp.error or resp.headers.get("Location") or resp.headers.get("Content-Type"),
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }


def calibrate(checker: Checker) -> None:
    """Confirm the availability signal still behaves as expected before a run."""
    nonsense = "zq" + "".join(random.choices(string.ascii_lowercase + string.digits, k=14))
    for handle, expected in ((checker.target.known_taken, TAKEN), (nonsense, AVAILABLE)):
        got = checker.check(handle)
        if got["verdict"] != expected:
            sys.exit(
                f"Calibration failed: @{handle} should be {expected} but got "
                f"{got['verdict']} (HTTP {got['status']}, {got['detail']}).\n"
                "The target's behaviour has probably changed; results would be unreliable."
            )
    print("Calibration OK: control handles classified as expected.")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def load_done(results_path: Path) -> set[str]:
    """Handles with a definite verdict from earlier runs (unknowns get retried)."""
    done: set[str] = set()
    if results_path.exists():
        with results_path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("verdict") in (TAKEN, AVAILABLE):
                    done.add(row["handle"])
    return done


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("handles", nargs="*", help="handles to check directly")
    p.add_argument("--target", choices=TARGETS, default="fomo")
    p.add_argument("--wordlist", type=Path, help="file with one handle per line")
    p.add_argument("--pattern", action="append", default=[],
                   help="generate handles: L=letter D=digit C=consonant V=vowel A=alnum, "
                        "other chars literal (e.g. CVC, LLDD). Repeatable.")
    p.add_argument("--limit", type=int, default=500, help="max handles per run (default 500)")
    p.add_argument("--rate", type=float, default=2.0, help="requests/second overall (default 2)")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--retries", type=int, default=3)
    p.add_argument("--out", type=Path, default=Path("results"), help="output directory")
    p.add_argument("--no-calibrate", action="store_true", help="skip the control-handle check")
    args = p.parse_args()

    if not 0 < args.rate <= 5:
        p.error("--rate must be between 0 and 5 requests/second")

    target = TARGETS[args.target]
    sources: list[Iterable[str]] = [args.handles]
    if args.wordlist:
        sources.append(from_wordlist(args.wordlist))
    sources.extend(from_pattern(pat) for pat in args.pattern)

    args.out.mkdir(parents=True, exist_ok=True)
    results_path = args.out / f"{target.name}.jsonl"
    available_path = args.out / f"{target.name}-available.txt"

    done = load_done(results_path)
    todo = list(itertools.islice(clean(itertools.chain(*sources), target, done), args.limit))
    if not todo:
        sys.exit("Nothing to check (no valid new handles). Pass handles, --wordlist or --pattern.")

    checker = Checker(target, args.rate, args.timeout, args.retries)
    if not args.no_calibrate:
        calibrate(checker)

    eta = len(todo) / args.rate
    print(f"Checking {len(todo)} handles on {target.name} at {args.rate}/s (~{eta:.0f}s). "
          f"{len(done)} already known, skipped.")

    counts = {TAKEN: 0, AVAILABLE: 0, UNKNOWN: 0}
    write_lock = threading.Lock()
    with results_path.open("a", encoding="utf-8") as results, \
            available_path.open("a", encoding="utf-8") as available, \
            ThreadPoolExecutor(max_workers=args.workers) as pool:

        def work(handle: str) -> None:
            row = checker.check(handle)
            with write_lock:  # written as we go, so Ctrl+C loses nothing
                counts[row["verdict"]] += 1
                results.write(json.dumps(row) + "\n")
                results.flush()
                if row["verdict"] == AVAILABLE:
                    available.write(handle + "\n")
                    available.flush()
                if row["verdict"] != TAKEN:
                    print(f"  {row['verdict']:<9} @{handle}")

        try:
            list(pool.map(work, todo))
        except KeyboardInterrupt:
            pool.shutdown(wait=False, cancel_futures=True)
            print("\nInterrupted - progress so far is saved.")

    print(f"Done. taken={counts[TAKEN]} available={counts[AVAILABLE]} unknown={counts[UNKNOWN]}")
    print(f"Full log: {results_path}   Available: {available_path}")


if __name__ == "__main__":
    main()
