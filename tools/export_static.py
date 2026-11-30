"""Write the story as static files for a host that cannot run the app (GitHub Pages).

The page is one document plus an allowlisted set of assets, so the export is the
app's own rendered HTML with two adjustments a static host needs:

- asset URLs become relative, so the site works under a sub-path such as /portfolio/;
- the Content-Security-Policy moves into a meta tag, because a static host sends
  no custom response headers. Directives a meta tag cannot carry are dropped.

Only files in the app's validated static inventory are copied.
"""

import argparse
import os
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# `frame-ancestors` is ignored in a meta policy; everything else carries over.
META_UNSUPPORTED = ("frame-ancestors",)
ASSET_URL = re.compile(r'\b(href|src)="/static/')
HEAD_CHARSET = '<meta charset="utf-8" />'


class ExportError(RuntimeError):
    """The rendered page is not what this exporter knows how to make static."""


def meta_policy(header: str) -> str:
    directives = [part.strip() for part in header.split(";") if part.strip()]
    kept = [part for part in directives if part.split()[0] not in META_UNSUPPORTED]
    return "; ".join(kept)


def render() -> tuple[str, str, frozenset[str], Path]:
    """Return the page HTML, its CSP header, the asset inventory and the static root."""
    # Import here so the environment below is in place before the app reads it.
    os.environ["PORTFOLIO_ENV"] = "development"
    os.environ["PORTFOLIO_HSTS"] = "0"
    import sys

    sys.path.insert(0, str(ROOT))
    from app import STATIC_ROOT, create_app

    application = create_app()
    response = application.test_client().get("/", base_url="http://127.0.0.1")
    if response.status_code != 200:
        raise ExportError(
            f"The app returned {response.status_code} for /; fix it and export again."
        )
    policy = response.headers.get("Content-Security-Policy")
    if not policy:
        raise ExportError(
            "The app sent no Content-Security-Policy; refusing to export without one."
        )
    assets = application.extensions["portfolio"]["assets"]
    return response.get_data(as_text=True), policy, frozenset(assets), STATIC_ROOT


def make_static(html: str, policy: str) -> str:
    if html.count(HEAD_CHARSET) != 1:
        raise ExportError(
            "Expected one charset meta tag to anchor the policy; update the exporter."
        )
    relative, count = ASSET_URL.subn(r'\1="static/', html)
    if count == 0 or 'src="/' in relative or 'href="/' in relative:
        raise ExportError("Found a root-relative URL the exporter does not rewrite.")
    # Values are the app's own fixed directives; quotes inside are single quotes.
    if '"' in policy:
        raise ExportError("The policy contains a double quote and cannot be placed in a meta tag.")
    content = meta_policy(policy)
    tag = f'{HEAD_CHARSET}\n    <meta http-equiv="Content-Security-Policy" content="{content}" />'
    return relative.replace(HEAD_CHARSET, tag)


def export(destination: Path) -> int:
    html, policy, assets, static_root = render()
    if destination.exists():
        if not destination.is_dir() or any(destination.iterdir()):
            raise ExportError(
                f"{destination} exists and is not an empty directory; choose another."
            )
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "index.html").write_text(make_static(html, policy), encoding="utf-8")
    # GitHub Pages otherwise runs Jekyll, which is unnecessary here.
    (destination / ".nojekyll").write_text("", encoding="utf-8")
    for name in sorted(assets):
        target = destination / "static" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(static_root / name, target)
    return len(assets)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destination", type=Path, help="empty or new directory to write into")
    arguments = parser.parse_args()
    try:
        count = export(arguments.destination)
    except ExportError as error:
        raise SystemExit(f"Static export failed: {error}") from None
    print(f"Static export: index.html and {count} assets")


if __name__ == "__main__":
    main()
