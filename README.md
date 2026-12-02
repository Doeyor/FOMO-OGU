# OG handle finder (baseline)

Checks whether short or desirable handles already have a public profile on
[fomo.family](https://fomo.family). Read-only: unauthenticated GETs only, no
login, no claiming.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

`truststore` is the only dependency; it makes Python verify TLS with the
Windows certificate store. Everything else is standard library.

## Usage

```powershell
.venv\Scripts\python ogfinder.py alpha whale moon
.venv\Scripts\python ogfinder.py --wordlist wordlist.txt
.venv\Scripts\python ogfinder.py --pattern CVCV --limit 200
```

Pattern letters: `L` letter, `D` digit, `C` consonant, `V` vowel, `A`
alphanumeric; anything else is literal (`--pattern "ogDD"` gives og00..og99).

Results land in `results/fomo.jsonl` (every check) and
`results/fomo-available.txt`. Re-running skips handles that already have a
definite verdict, so a big list can be worked through in several runs.

## How it works

1. **Candidates** - handles from the command line, a wordlist, or a pattern,
   lowercased, validated against the target's handle rules, de-duplicated.
2. **Probe** - Fomo renders a share card per profile at
   `image-renderer.fomo.cloud/og/profile/<handle>/card.png`. An existing
   profile returns `200 image/png`; an unknown handle redirects to the generic
   `og-image.png`. The redirect is not followed and the image body is not read.
3. **Classify** - `taken`, `available`, or `unknown`. Anything that is not one
   of the two recognised responses is `unknown`, never `available`.
4. **Calibrate** - each run first checks a known-taken handle and a random
   nonsense one and aborts if either is misclassified, so a change on Fomo's
   side cannot silently produce wrong results.
5. **Pace** - one global throttle (default 2 requests/second, hard cap 5),
   shared backoff on 429/5xx that honours `Retry-After`, 500 handles per run by
   default.

## Caveats

- `available` means "no public profile", not "you can register it". Reserved
  names show up as available (`fomo` does), and banned or deleted handles may too.
  The only authoritative check is the app's own signup/rename screen.
- Handles must be 4-25 characters using letters, numbers and underscores
  (Fomo's rules). Handles are case-insensitive, so candidates are lowercased.
- This relies on an undocumented endpoint that can change or be rate limited
  at any time. Keep the rate low, and check Fomo's terms before running large
  sweeps.

## Adding another app

Add a `Target` to `TARGETS` in `ogfinder.py`: a URL template, a handle regex, a
known-taken control handle, and a `classify(Response)` function.
