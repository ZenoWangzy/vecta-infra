import re
import sys


EMAIL_PATTERN = (
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9-])"
)
PHONE_PATTERN = r"(?<![0-9])1[3-9][0-9]{9}(?![0-9])"
PRESERVED_PATTERN = (
    r"@sha256:[0-9a-fA-F]{64}"
    r"|(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])"
    r"|(?i:(?<![A-Za-z0-9_])(?:GITHUB_)?(?:RUN|JOB)_ID\s*[:=]\s*[0-9]+)"
)
IDENTIFIER_RE = re.compile(
    f"(?P<preserved>{PRESERVED_PATTERN})|(?P<email>{EMAIL_PATTERN})|(?P<phone>{PHONE_PATTERN})"
)


def filter_line(line: str) -> tuple[str, int]:
    replaced = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal replaced
        if match.group("preserved") is not None:
            return match.group("preserved")
        if match.group("email") is not None:
            address = match.group("email")
            if address.rsplit("@", 1)[1].lower() == "users.noreply.github.com":
                return address
            replaced += 1
            return "<account>"
        replaced += 1
        return "<phone>"

    return IDENTIFIER_RE.sub(replace, line), replaced


# One undecodable byte must not withhold the whole output.
sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape", newline="")
sys.stdout.reconfigure(encoding="utf-8", errors="surrogateescape", newline="")

total = 0
for input_line in sys.stdin:
    output_line, line_count = filter_line(input_line)
    sys.stdout.write(output_line)
    total += line_count

print(f"filtered_values={total}", file=sys.stderr)
