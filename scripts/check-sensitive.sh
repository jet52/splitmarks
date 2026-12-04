#!/usr/bin/env bash
# check-sensitive.sh — scan pushed commits for likely confidential ND-court data.
# Invoked by .githooks/pre-push in each jet52 repo, and by the machine-wide
# pre-push hook (~/.config/git/hooks) for repos that carry no check of their
# own. Bypass once with `git push --no-verify`; run by hand with
#   check-sensitive.sh --range A..B
#
# One file, kept identical everywhere it is installed (the jet52 repos and
# ~/.config/git/hooks). ndlaw carries its own variant: its corpus is published
# opinions, so it skips docket numbers but runs checks 6 and 7 below.
#
# Two kinds of text are scanned for every pushed commit: the lines it adds,
# and its commit message. Messages matter as much as code: of the matters the
# jet52 repos once named before their opinions were filed, most were named in
# commit messages (a party name followed by "session" or "redline"), which an
# added-lines-only scan never read.
#
# Checks (1-4 run on added lines and messages):
#   1. ND Supreme Court docket numbers (20000000-20269999)
#   2. ND district-court docket numbers (NN-YYYY-XX-NNNNN)
#   3. Confidential-case captions (adoption, TPR, juvenile initials); a
#      caption whose own citation is a pre-2017 opinion is published and
#      passes (JT 2026-11-28)
#   4. Credentials (GitHub, Anthropic/OpenAI, AWS, Slack, private keys,
#      Cloudflare tokens)
#   5. Binary documents being added (.pdf, .docx, ...)
#   6. Matters on this machine: docket numbers and party names read, at push
#      time, from the case folders (default ~/Work). The list is built fresh
#      on every push and never written into the repo. A matter whose docket
#      has an opinion in the local ndlaw corpus is released and is skipped.
#   7. Commit messages only: a name joined to work-product words ("Smith
#      redline", "Jones session", "Doe draft"), and any case caption that is
#      not a released ND opinion in the local corpus or a stock placeholder.
#
# Local configuration (never committed), in ~/.config/jet-sensitive/:
#   case-dirs   one directory per line to read matters from (default ~/Work;
#               JET_CASE_DIRS, colon-separated, adds more)
#   terms.txt   extra literal terms to block, one per line
#   ignore.txt  terms or captions checks 6-7 never flag, one per line
# Repo exemptions for every check: one regex per line in .sensitive-check-allow
# (blank lines and # comments ignored).
# The ndlaw corpus is found at $NDLAW_DB, ~/code/ndlaw-dev/opinions.db, or
# ~/code/ndlaw-mcp/opinions.db. Without it, every local matter is treated as
# unreleased and every caption in a message is flagged.

set -euo pipefail

ZERO="0000000000000000000000000000000000000000"
errors=0

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT

# Placeholders used in our own docs; do not flag.
PLACEHOLDER_DOCKETS='20990001|20990002|20990003|20990004|20000000|12345678|99999999'
PLACEHOLDER_DC='00-0000-CV-00000'

# Repo-local exemptions: one regex per line in .sensitive-check-allow
# (blank lines and # comments ignored — an empty alternative would match everything).
ALLOW_FILE=".sensitive-check-allow"
allow_grep() {
  local pat=""
  [ -f "$ALLOW_FILE" ] && pat="$(grep -v '^#' "$ALLOW_FILE" | grep -v '^[[:space:]]*$' | paste -sd '|' - || true)"
  if [ -n "$pat" ]; then grep -vE "$pat" || true; else cat; fi
}

# Checks 6 and 7. Python (stdlib only) for the folder walk, the corpus
# lookups and the caption parsing; reads the scanned text from argv[1]
# (added lines) and argv[2] (commit messages), prints one finding per line.
read -r -d '' MATTER_CHECK <<'PY' || true
import os, re, sqlite3, sys
from pathlib import Path

added = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
messages = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace")
home = Path.home()
cfg = home / ".config" / "jet-sensitive"

def lines_of(name):
    p = cfg / name
    if not p.is_file():
        return []
    return [l.strip() for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.lstrip().startswith("#")]

ignore = set(lines_of("ignore.txt"))

db = None
for cand in (os.environ.get("NDLAW_DB"), home / "code/ndlaw-dev/opinions.db",
             home / "code/ndlaw-mcp/opinions.db"):
    if cand and Path(cand).is_file():
        try:
            db = sqlite3.connect(f"file:{cand}?mode=ro", uri=True)
            db.execute("select 1 from opinions limit 1")
            break
        except sqlite3.Error:
            db = None

def released_docket(d):
    return bool(db and db.execute(
        "select 1 from opinions where docket_number = ? limit 1", (d,)).fetchone())

# Words that name no one: legal entities, places, roles, and file-name parts.
GENERIC = set("""State County City Estate Interest Matter Guardianship
Conservatorship Department Dept Bureau Board Insurance Company Corporation
Corp Services Service Transportation Workforce Safety Human Health North
Dakota Trust Bank Farms Farm Construction Constr Properties Investments
Holdings Partners Partnership Association Assoc Township School District
Public Commission Industrial Energy Resources Minerals Mineral Land Group
Family Living Credit Serv Financial Federal National United States America
Mutual Home Homes Center Medical Hospital Clinic Care Valley Lake River Water
Ranch Electric Power Cooperative Disciplinary Petition Application Juvenile
Adoption Commissioner Director Secretary Attorney General Office Court Clerk
Judge Supreme Fargo Bismarck Minot Grand Forks Burleigh Cass Ward Stark Morton
Mandan Dickinson Jamestown Williston Inc Others Unknown Persons Heirs Opinion
Memo MemoPacket Packet Bench Highlight Summary Draft Redline REDLINE ANALYSIS
CITE REVIEW Combined Comparison Legis Assembly Legislative Landowners NDIC
NDDOT NDDHHS WSI""".split())
# Surnames too common to block as bare words: flagged only in a caption.
COMMON = set("""Smith Johnson Anderson Olson Peterson Nelson Larson Miller
Hanson Erickson Schmidt Wagner Brown Jones Williams Wilson Davis Martin
Thompson White Baker Hall Allen King Wright Scott Green Greene Adams Clark
Lewis Walker Young Moore Taylor Thomas Jackson Harris Lee Martinez Robinson
Garcia Lopez Hill Lake Newman Hess Paul Doe Roe""".split())

dirs = [d for d in os.environ.get("JET_CASE_DIRS", "").split(os.pathsep) if d]
dirs += lines_of("case-dirs")
if not dirs:
    dirs = [str(home / "Work")]

DOCKET = re.compile(r"(?<!\d)(20\d{6})(?!\d)")
CAPFILE = re.compile(r"([A-Za-z][A-Za-z.&'-]*?)-v-([A-Za-z][A-Za-z.&'-]*?)"
                     r"(?=_|\.|$| |-(?:ANALYSIS|CITE|Opinion|Memo|REDLINE))")
matters = {}
for root in dirs:
    root = Path(root).expanduser()
    if not root.is_dir():
        continue
    base = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).parts) - base
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and not d.endswith("_pdfs")]
        if depth >= 3:
            dirnames[:] = []
        for name in [Path(dirpath).name] + dirnames + filenames:
            dockets = DOCKET.findall(name)
            for d in dockets:
                words = matters.setdefault(d, {})
                for m in CAPFILE.finditer(name):
                    sides = [[w for w in re.split(r"[-.]", s) if w]
                             for s in m.groups()]
                    for i, side in enumerate(sides):
                        opp = sides[1 - i]
                        for w in side:
                            if len(w) >= 4 and w[:1].isupper() and w not in GENERIC:
                                words.setdefault(w, set()).update(
                                    o for o in opp if len(o) >= 2)

terms = []   # (label, compiled regex)
for d, words in sorted(matters.items()):
    if d.startswith("2099") or released_docket(d):
        continue
    terms.append((f"docket {d}", re.compile(rf"(?<!\d){d}(?!\d)")))
    for w, opp in sorted(words.items()):
        if w in ignore:
            continue
        if w in COMMON:
            # A common surname only in this matter's own pairing (the
            # surname against the other party named in the folder), never
            # against a stock placeholder opponent.
            o = "|".join(re.escape(x) for x in sorted(opp)) or "[A-Z]\\w+"
            pat = (rf"\b{w}(?:,? et al\.)? v\. (?:[\w.]+ ){{0,2}}(?:{o})\b"
                   rf"|\b(?:{o})(?:,? et al\.)? v\. (?:[\w.]+ ){{0,2}}{w}\b"
                   rf"|\b{w}-v-(?:{o})\b|\b(?:{o})-v-{w}\b")
        else:
            pat = rf"\b{re.escape(w)}\b"
        terms.append((f"party name {w} (docket {d})", re.compile(pat)))
for t in lines_of("terms.txt"):
    if t not in ignore:
        terms.append((f"term {t}", re.compile(re.escape(t))))

findings = []
for label, rx in terms:
    for src, text in (("added line", added), ("commit message", messages)):
        for line in text.splitlines():
            if rx.search(line):
                findings.append(f"6|{label} in {src}: {line.strip()[:120]}")
                break

# 6a. Work-product phrasing in a message: a name and a word for chambers work.
TOOLS = set("""Claude Cowork Code Opus Sonnet Fable Haiku Mythos Web Chrome
Python Word Pass Projects Desktop Terminal New This That The Each One Every
Same Previous Next Last First Second Audit Review Test Main Bench Interactive
Remote Local Cloud Its Their Our Your Any Earlier Later Prior Final Another
Single Long Short Real Sample Example Fictional Placeholder Debug Live Fresh""".split())
WORK = re.compile(r"\b((?:[A-Z][\w.'’&-]+ v\. )?([A-Z][\w'’-]+)) "
                  r"(redline|redlines|session|draft|drafts|bench memo|memo|case folder)\b")
for line in messages.splitlines():
    for m in WORK.finditer(line):
        if m.group(2) in TOOLS or m.group(1) in ignore:
            continue
        findings.append(f"7|matter named with work product ({m.group(0)!r}) in "
                        f"commit message: {line.strip()[:120]}")

# 6b. A caption in a message that is not a released ND opinion.
PLACEHOLDER = re.compile(r"^(Smith|Doe|Roe|Jones|Party|Example|Alpha|Gamma|"
                         r"Acme|Plaintiff|State) v\. (Smith|Doe|Roe|Jones|Party|"
                         r"Example|Beta|Delta|Acme|Defendant|State|Brown)$")
CAPTION = re.compile(r"\b((?:State ex rel\. )?[A-Z][\w.'’&-]+(?: [A-Z][\w.'’&-]+){0,3}"
                     r") v\. ([A-Z][\w.'’&-]+(?: [A-Z][\w.'’&-]+){0,3})")
def released_caption(a, b):
    if not db:
        return False
    keys = [s.split()[-1].strip(".,") for s in (a, b)
            if s.split()[-1] not in ("State", "Dakota")]
    if not keys:
        return True
    q = ("select 1 from opinions where " +
         " and ".join(["case_name like ?"] * len(keys)) + " limit 1")
    return bool(db.execute(q, [f"%{k}%" for k in keys]).fetchone())
seen = set()
for line in messages.splitlines():
    for m in CAPTION.finditer(line):
        cap = f"{m.group(1)} v. {m.group(2)}"
        if cap in seen or cap in ignore or PLACEHOLDER.match(cap):
            continue
        seen.add(cap)
        if not released_caption(m.group(1), m.group(2)):
            findings.append(f"7|caption not found as a released ND opinion "
                            f"({cap}) in commit message: {line.strip()[:120]}")

if not db:
    findings.append("note|no local ndlaw corpus found: released matters "
                    "cannot be told apart, so every caption is flagged")
print("\n".join(findings))
PY

# Arguments are git-log revision arguments, passed separately: a new ref is
# scanned as `<sha> --not --remotes`, which git rejects if quoted as one word.
# A git failure fails the push rather than passing an empty diff. Two files
# are left out of the diff: the allow file (it is the rulebook, so every
# pattern it lists reads as a hit against its own rules) and this script
# (its comments and patterns quote what it looks for).
scan_range() {
  local log
  if ! log=$(git log --format='' -p "$@" -- . ":(exclude)$ALLOW_FILE" \
               ":(exclude)scripts/check-sensitive.sh" 2>&1); then
    echo "[pre-push] could not read the commits being pushed ($*):"
    echo "$log" | sed 's/^/  /'
    errors=$((errors+1))
    return
  fi

  local msgs
  if ! msgs=$(git log --format='%B' "$@" 2>&1); then
    echo "[pre-push] could not read the commit messages being pushed ($*):"
    echo "$msgs" | sed 's/^/  /'
    errors=$((errors+1))
    return
  fi
  local added scanned
  added=$(echo "$log" | grep -aE '^\+' || true)
  scanned=$(printf '%s\n%s\n' "$added" "$msgs")

  # 1. ND Supreme Court docket 2000-2026 series
  local sc_hits
  sc_hits=$(echo "$scanned" \
    | grep -oE '(^|[^0-9])20(0[0-9]|1[0-9]|2[0-6])[0-9]{4}([^0-9]|$)' \
    | grep -oE '20[0-9]{6}' \
    | grep -vE "^($PLACEHOLDER_DOCKETS)$" \
    | allow_grep | sort -u || true)
  if [ -n "$sc_hits" ]; then
    echo "[pre-push] possible real Supreme Court docket(s):"
    echo "$sc_hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 2. ND district-court docket NN-YYYY-XX-NNNNN
  local dc_hits
  dc_hits=$(echo "$scanned" \
    | grep -oE '(^|[^0-9-])[0-9]{1,2}-20(0[0-9]|1[0-9]|2[0-6])-[A-Z]{2}-[0-9]{1,5}([^0-9]|$)' \
    | grep -oE '[0-9]{1,2}-20[0-9]{2}-[A-Z]{2}-[0-9]{1,5}' \
    | grep -vE "^$PLACEHOLDER_DC\$" \
    | allow_grep | sort -u || true)
  if [ -n "$dc_hits" ]; then
    echo "[pre-push] possible real district-court docket(s):"
    echo "$dc_hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 3. Confidential-case captions
  # Matched per caption, not per line, so a long generated list is judged by
  # each caption in it. The lead words are case-insensitive but the initials
  # must be capitals: 'adoption of the Constitution' is not 'Adoption of ABC'
  # (a case-blind [A-Z]{2,5} matched 'the'). A caption whose own citation --
  # the first one after it, before the next ';' or line end -- is an opinion
  # issued before 2017 is published and not sensitive (JT 2026-11-28): a
  # neutral cite '2009 ND 177' / '2014 ND App 3', a '(N.D. 1994)'
  # parenthetical, or an N.D. Reports / first-series N.W. cite. Hits print
  # as excerpts, since a matching line can run to kilobytes.
  local cap_hits
  cap_hits=$(echo "$scanned" \
    | grep -vE 'Example|Sample|Placeholder' \
    | allow_grep \
    | perl -ne '
        while (/((?i:adoption)[- ]of[- ](?:(?:[A-Z]\.){1,5}|[A-Z]{2,5}\b)|\b(?i:in re) (?:(?:[A-Z]\.){2,5}|[A-Z]{2,5}\b)|(?i:interest) of [A-Z]\.|(?i:termination[- ]of[- ]parental))/g) {
          my ($cap, $at) = ($1, $-[1]);
          my $tail = substr($_, $at, 300);
          $tail =~ s/[;\n].*//s;
          my $old = 0;
          if ($tail =~ /\b((?:18|19|20)\d\d) ND(?: App)? \d+/)          { $old = $1 < 2017 }
          elsif ($tail =~ /\(N\.\s?D\.(?:\s?Ct\.\s?App\.)?\s*((?:18|19|20)\d\d)\)/) { $old = $1 < 2017 }
          elsif ($tail =~ /\b\d+ N\.\s?D\. \d+|\b\d+ N\.\s?W\. \d+/)  { $old = 1 }
          next if $old;
          my $ex = substr($_, $at, 100); $ex =~ s/\s+$//;
          print "$ex\n";
        }' \
    | head -5 || true)
  if [ -n "$cap_hits" ]; then
    echo "[pre-push] possible confidential-case caption(s):"
    echo "$cap_hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 4. Credentials
  local cred_hits
  cred_hits=$(echo "$scanned" \
    | grep -oE 'ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(ant-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(cloudflare|cf)[-_]?token[[:space:]]*[:=][[:space:]]*[A-Za-z0-9_-]{16,}' \
    | allow_grep | sort -u | head -10 || true)
  if [ -n "$cred_hits" ]; then
    echo "[pre-push] possible credential(s):"
    echo "$cred_hits" | cut -c1-12 | sed 's/^/  /; s/$/…/'
    errors=$((errors+1))
  fi

  # 5. Binary documents being added
  local bins
  bins=$(git log --format='' --diff-filter=A --name-only "$@" \
    | grep -iE '\.(pdf|docx|doc|rtf|xlsx|pptx)$' \
    | allow_grep || true)
  if [ -n "$bins" ]; then
    echo "[pre-push] binary document(s) being added:"
    echo "$bins" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 6-7. Matters on this machine; matter references in commit messages.
  printf '%s\n' "$added" > "$TMPD/added"
  printf '%s\n' "$msgs" > "$TMPD/msgs"
  if ! command -v python3 >/dev/null 2>&1; then
    echo "[pre-push] python3 not found: local-matter and commit-message checks did not run."
    errors=$((errors+1))
    return
  fi
  local matter_out
  if ! matter_out=$(python3 -c "$MATTER_CHECK" "$TMPD/added" "$TMPD/msgs" 2>&1); then
    echo "[pre-push] local-matter check failed to run:"
    echo "$matter_out" | sed 's/^/  /'
    errors=$((errors+1))
    return
  fi
  local hits notes
  hits=$(echo "$matter_out" | grep -E '^[67]\|' | cut -d'|' -f2- | allow_grep || true)
  notes=$(echo "$matter_out" | grep -E '^note\|' | cut -d'|' -f2- || true)
  [ -n "$notes" ] && echo "$notes" | sed 's/^/[pre-push] note: /'
  if [ -n "$hits" ]; then
    echo "[pre-push] possible reference(s) to unreleased matters:"
    echo "$hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi
}

if [ "${1:-}" = "--range" ]; then
  scan_range "$2"
else
  while read -r local_ref local_sha remote_ref remote_sha; do
    [ -n "${local_sha:-}" ] || continue
    [ "$local_sha" = "$ZERO" ] && continue  # branch deletion
    if [ "$remote_sha" = "$ZERO" ]; then
      scan_range "$local_sha" --not --remotes
    else
      scan_range "$remote_sha..$local_sha"
    fi
  done
fi

if [ $errors -gt 0 ]; then
  echo
  echo "[pre-push] $errors sensitive-content check(s) failed."
  echo "[pre-push] Review above. A known-safe pattern: add it to $ALLOW_FILE (repo) or, for"
  echo "[pre-push] checks 6-7, ~/.config/jet-sensitive/ignore.txt (local). Bypass once: git push --no-verify"
  exit 1
fi
exit 0
