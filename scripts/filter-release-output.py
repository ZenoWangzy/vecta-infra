import re
import sys


LOCAL_CHAR = r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]"
# A match starts only where a run of local-part characters starts, so a long line without "@" is scanned once.
# The repeat takes addresses that touch each other, such as "a@example.com|b@example.com".
EMAIL_RE = re.compile(
    rf"(?<!{LOCAL_CHAR})(?:{LOCAL_CHAR}+(?:@|%40)"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9-]))+"
)
PHONE_RE = re.compile(
    r"(?P<preserved>@sha256:[0-9a-fA-F]{64}"
    r"|(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])"
    r"|(?i:(?<![A-Za-z0-9_])(?:GITHUB_)?(?:RUN|JOB)_ID\"?\s*[:=]\s*[0-9]+)"
    r"|(?<=/runs/)[0-9]+|(?<=/job/)[0-9]+|(?<=/jobs/)[0-9]+)"
    r"|(?<![0-9])(?:\+86[- ]?1[3-9][0-9][- ]?[0-9]{4}[- ]?[0-9]{4}|(?:86)?1[3-9][0-9]{9})(?![0-9])"
)


def filter_line(line: str) -> tuple[str, int]:
    replaced = 0

    def replace_email(match: re.Match[str]) -> str:
        nonlocal replaced
        domains = re.split("@|%40", match.group())[1:]
        if len(domains) == 1 and domains[0].lower() == "users.noreply.github.com":
            return match.group()
        replaced += len(domains)
        return "<account>"

    def replace_phone(match: re.Match[str]) -> str:
        nonlocal replaced
        if match.group("preserved") is not None:
            return match.group()
        replaced += 1
        return "<phone>"

    return PHONE_RE.sub(replace_phone, EMAIL_RE.sub(replace_email, line)), replaced


# One undecodable byte must not withhold the whole output.
sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape", newline="")
sys.stdout.reconfigure(encoding="utf-8", errors="surrogateescape", newline="")

total = 0
for input_line in sys.stdin:
    output_line, line_count = filter_line(input_line)
    sys.stdout.write(output_line)
    total += line_count

print(f"filtered_values={total}", file=sys.stderr)
