"""CLI entrypoint for search audit."""

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

from ..core.config import load_config
from ..core.orchestrator import run_audit
from ..generators.storefront import (
    BASELINE_SIZE,
    language,
    load_queries,
    matching_pack,
    storefront_baseline,
)

# Load environment variables
load_dotenv()

# Allowed URL schemes to prevent SSRF attacks
ALLOWED_URL_SCHEMES = {"http", "https"}


def validate_url(url: str) -> str:
    """Validate URL to prevent SSRF attacks.

    Args:
        url: URL to validate

    Returns:
        Validated URL

    Raises:
        ValueError: If URL scheme is not allowed or URL is malformed
    """
    try:
        parsed = urlparse(url)

        # Check for valid scheme
        if not parsed.scheme:
            raise ValueError(f"URL must include a scheme (http:// or https://): {url}")

        if parsed.scheme.lower() not in ALLOWED_URL_SCHEMES:
            raise ValueError(
                f"URL scheme '{parsed.scheme}' is not allowed. "
                f"Only {', '.join(ALLOWED_URL_SCHEMES)} are permitted."
            )

        # Check for valid host
        if not parsed.netloc:
            raise ValueError(f"URL must include a host: {url}")

        # Block localhost/internal IPs in production-like scenarios
        # Note: For legitimate internal audits, this can be bypassed with a flag
        hostname = parsed.hostname or ""
        blocked_hosts = {
            "localhost",
            "127.0.0.1",
            "0.0.0.0",  # nosec B104 - not binding, blocking this address
            "::1",
        }

        # Check for internal IP ranges (basic check)
        if hostname in blocked_hosts:
            raise ValueError(
                f"Cannot audit internal/localhost URLs for security reasons: {url}. "
                "Use --allow-internal flag if this is intentional."
            )

        # Check for internal IP ranges
        if hostname.startswith(
            (
                "10.",
                "192.168.",
                "172.16.",
                "172.17.",
                "172.18.",
                "172.19.",
                "172.20.",
                "172.21.",
                "172.22.",
                "172.23.",
                "172.24.",
                "172.25.",
                "172.26.",
                "172.27.",
                "172.28.",
                "172.29.",
                "172.30.",
                "172.31.",
                "169.254.",
            )
        ):
            raise ValueError(
                f"Cannot audit internal network URLs for security reasons: {url}. "
                "Use --allow-internal flag if this is intentional."
            )

        return url

    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Invalid URL '{url}': {e}") from e


def setup_logging(level: str = "INFO") -> None:
    """Setup logging configuration.

    Args:
        level: Logging level
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args() -> argparse.Namespace:
    """Parse command line arguments.

    Returns:
        Parsed arguments
    """
    parser = argparse.ArgumentParser(
        description="Agentic Search Audit - Evaluate on-site search quality",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run audit on Nike.com with predefined queries
  search-audit --site nike

  # Run with custom config and queries
  search-audit --config configs/sites/custom.yaml --queries data/queries/custom.json

  # Run with specific URL
  search-audit --url https://www.example.com --queries queries.json

  # Run in headed mode (visible browser)
  search-audit --site nike --no-headless

  # Specify custom output directory
  search-audit --site nike --output ./my-audit-results
        """,
    )

    parser.add_argument(
        "--site",
        type=str,
        help="Site name (looks for configs/sites/{site}.yaml)",
    )

    parser.add_argument(
        "--url",
        type=str,
        help="Site URL (overrides config)",
    )

    parser.add_argument(
        "--config",
        type=Path,
        help="Path to config file (default: configs/default.yaml)",
    )

    parser.add_argument(
        "--queries",
        type=Path,
        help="Path to queries JSON file (default: data/queries/{site}.json)",
    )

    parser.add_argument("--locale", help="Storefront locale, for example en-US or ja-JP")

    parser.add_argument(
        "--output",
        type=Path,
        help="Output directory for results (overrides config)",
    )

    parser.add_argument(
        "--headless",
        action="store_true",
        default=None,
        help="Run browser in headless mode (default: true)",
    )

    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="Run browser in headed mode (visible)",
    )

    parser.add_argument(
        "--top-k",
        type=int,
        help="Number of top results to extract (default: 10)",
    )

    parser.add_argument(
        "--seed",
        type=int,
        help="Random seed for reproducible LLM outputs",
    )

    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO)",
    )

    parser.add_argument(
        "--ignore-robots",
        action="store_true",
        help="Ignore robots.txt restrictions (not recommended for production use)",
    )

    parser.add_argument(
        "--auto-generate",
        action="store_true",
        help="Select a baseline from storefront catalog terms using the configured LLM",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the selected queries and exit before starting a browser",
    )

    parser.add_argument(
        "--allow-internal",
        action="store_true",
        help="Allow auditing internal/localhost URLs (security risk - use with caution)",
    )

    parser.add_argument(
        "--browser",
        type=str,
        choices=[
            "playwright",
            "cdp",
            "undetected",
            "chrome_devtools_mcp",
            "kimi_webbridge",
            "playwright_mcp",
            "claude_in_chrome",
        ],
        help=(
            "Browser backend: playwright (default), undetected, cdp (attach over CDP), "
            "chrome_devtools_mcp / kimi_webbridge / playwright_mcp (drive your real Chrome "
            "through a local bridge), claude_in_chrome (attended Claude Code session)"
        ),
    )

    parser.add_argument(
        "--cdp-endpoint",
        type=str,
        help="CDP WebSocket endpoint, e.g. ws://localhost:9222 (requires --browser cdp)",
    )

    parser.add_argument(
        "--bridge-mode",
        type=str,
        choices=["autoconnect", "browser_url", "launch"],
        help="chrome_devtools_mcp / playwright_mcp: how to reach Chrome (default: autoconnect)",
    )

    parser.add_argument(
        "--browser-url",
        type=str,
        help="Remote-debugging URL of a running Chrome, e.g. http://127.0.0.1:9222 "
        "(implies --bridge-mode browser_url)",
    )

    parser.add_argument(
        "--bridge-session",
        type=str,
        help="kimi_webbridge: session / tab-group name for this run",
    )

    parser.add_argument(
        "--allow-profile-mutations",
        action="store_true",
        help="Bridge backends: permit user-agent override and cookie clearing on the real profile",
    )

    parser.add_argument(
        "--max-queries",
        type=int,
        default=None,
        help="Maximum number of queries to run (useful for demos/testing)",
    )

    parser.add_argument(
        "--vision",
        action="store_true",
        help="Use LLM vision to extract results from screenshots (no CSS selectors needed)",
    )

    parser.add_argument(
        "--pdp",
        action="store_true",
        help="Click into product detail pages to extract and evaluate PDP data",
    )

    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume a previous audit run by reusing the most recent run directory for the site",
    )

    parser.add_argument(
        "--pdf",
        action="store_true",
        help="Generate a PDF version of the HTML report (requires weasyprint)",
    )

    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("SITE_A", "SITE_B"),
        help="Compare two sites' search quality (e.g., --compare mixbook shutterfly)",
    )

    parser.add_argument(
        "--triage-run", type=Path, help="Build an evidence-linked review queue from a saved run"
    )
    parser.add_argument(
        "--rescore-run",
        type=Path,
        help="Recover unscored saved results without launching a browser",
    )
    parser.add_argument(
        "--rescore-all",
        action="store_true",
        help="Also reevaluate previously successful judgments in the new output",
    )
    return parser.parse_args()


async def main_async() -> int:
    """Async main function.

    Returns:
        Exit code
    """
    args = parse_args()

    # Setup logging
    setup_logging(args.log_level)
    logger = logging.getLogger(__name__)

    try:
        if args.rescore_all and not args.rescore_run:
            raise ValueError("--rescore-all requires --rescore-run")
        if args.rescore_run and (
            args.triage_run
            or args.compare
            or args.queries
            or args.dry_run
            or args.auto_generate
            or args.url
            or args.max_queries is not None
        ):
            raise ValueError(
                "Use --rescore-run with an existing capture directory and judge configuration only"
            )
        if args.triage_run:
            from ..report.triage import replay

            queue = replay(args.triage_run)
            logger.info("Reviewer queue saved to %s", queue)
            return 0

        # Handle comparison mode
        if args.compare:
            site_a_name, site_b_name = args.compare
            logger.info(f"Comparison mode: {site_a_name} vs {site_b_name}")

            from ..core.comparison import build_comparison, find_shared_queries
            from ..report.comparison_report import ComparisonReportGenerator

            # Load configs for both sites
            site_a_config_path = Path("configs") / "sites" / f"{site_a_name}.yaml"
            site_b_config_path = Path("configs") / "sites" / f"{site_b_name}.yaml"

            if not site_a_config_path.exists():
                logger.error(f"Site config not found: {site_a_config_path}")
                return 1
            if not site_b_config_path.exists():
                logger.error(f"Site config not found: {site_b_config_path}")
                return 1

            config_a = load_config(site_config_path=site_a_config_path)
            config_b = load_config(site_config_path=site_b_config_path)

            packs = Path("data/queries")
            pair_pack = args.queries or next(
                (
                    p
                    for p in (
                        packs / f"comparison_{site_a_name}_{site_b_name}.json",
                        packs / f"comparison_{site_b_name}_{site_a_name}.json",
                    )
                    if p.is_file()
                ),
                None,
            )
            if pair_pack:
                shared_query_objs = load_queries(pair_pack, language(config_a.site.locale))
            else:
                queries_a = await storefront_baseline(
                    config_a, packs / f"{site_a_name}.json", locale=config_a.site.locale
                )
                queries_b = await storefront_baseline(
                    config_b, packs / f"{site_b_name}.json", locale=config_b.site.locale
                )
                common = set(find_shared_queries(queries_a, queries_b))
                shared_query_objs = [q for q in queries_a if q.text in common]
            if args.max_queries and args.max_queries > 0:
                shared_query_objs = shared_query_objs[: args.max_queries]
            shared = [q.text for q in shared_query_objs]
            if not shared:
                logger.error(
                    "No shared baseline. Supply a --queries file relevant to both storefronts."
                )
                return 1
            if args.dry_run:
                for q in shared_query_objs:
                    print(f"  [{q.lang}] {q.text}")
                return 0

            logger.info(f"Running audit for {site_a_name}...")
            records_a = await run_audit(config=config_a, queries=shared_query_objs)

            logger.info(f"Running audit for {site_b_name}...")
            records_b = await run_audit(config=config_b, queries=shared_query_objs)

            # Build comparison
            result = build_comparison(
                site_a_name=site_a_name,
                site_b_name=site_b_name,
                site_a_records=records_a,
                site_b_records=records_b,
                shared_queries=shared,
            )

            # Generate comparison report
            comparison_dir = (
                Path(config_a.report.out_dir) / "comparisons" / (f"{site_a_name}_vs_{site_b_name}")
            )
            gen = ComparisonReportGenerator(result, comparison_dir)
            gen.generate()

            logger.info("=" * 60)
            logger.info("COMPARISON COMPLETE")
            logger.info("=" * 60)
            if not result.query_comparisons:
                logger.warning("No shared query had valid judgments on both sites")
                return 0
            a_fqi, a_mat = result.site_a_avg_fqi, result.site_a_maturity
            b_fqi, b_mat = result.site_b_avg_fqi, result.site_b_maturity
            logger.info(f"{site_a_name}: FQI {a_fqi:.2f} ({a_mat})")
            logger.info(f"{site_b_name}: FQI {b_fqi:.2f} ({b_mat})")
            logger.info(f"Overall Winner: {result.overall_winner}")
            logger.info(f"Reports saved to: {comparison_dir}")
            logger.info("=" * 60)

            return 0

        # Determine config path
        config_path = args.config
        site_config_path = None

        if args.site:
            # Look for site-specific config
            site_config_path = Path("configs") / "sites" / f"{args.site}.yaml"
            if not site_config_path.exists():
                logger.error(f"Site config not found: {site_config_path}")
                return 1

        # Build config overrides
        overrides = {}

        if args.url:
            # Validate URL to prevent SSRF
            try:
                if not args.allow_internal:
                    validate_url(args.url)
                else:
                    # Still validate scheme even with --allow-internal
                    parsed = urlparse(args.url)
                    if parsed.scheme.lower() not in ALLOWED_URL_SCHEMES:
                        logger.error(
                            f"URL scheme '{parsed.scheme}' is not allowed. "
                            f"Only {', '.join(ALLOWED_URL_SCHEMES)} are permitted."
                        )
                        return 1
            except ValueError as e:
                logger.error(str(e))
                return 1

            overrides["site"] = {"url": args.url, "search": {"search_url_template": None}}

        if args.no_headless:
            overrides["run"] = {"headless": False}
        elif args.headless:
            overrides["run"] = {"headless": True}

        if args.top_k:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["top_k"] = args.top_k

        if args.seed is not None:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["seed"] = args.seed

        if args.browser:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["browser_backend"] = args.browser

        if args.cdp_endpoint:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["cdp_endpoint"] = args.cdp_endpoint
            # Auto-switch to CDP backend when endpoint is provided
            if not args.browser:
                logger.warning("--cdp-endpoint provided without --browser cdp; switching to CDP")
                overrides["run"]["browser_backend"] = "cdp"

        bridge_overrides: dict[str, Any] = {}
        if args.bridge_mode:
            bridge_overrides["mode"] = args.bridge_mode
        if args.browser_url:
            bridge_overrides["browser_url"] = args.browser_url
            bridge_overrides.setdefault("mode", "browser_url")
        if args.bridge_session:
            bridge_overrides["session_name"] = args.bridge_session
        if args.allow_profile_mutations:
            bridge_overrides["allow_profile_mutations"] = True
        if bridge_overrides:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["bridge"] = bridge_overrides

        if args.ignore_robots:
            overrides["compliance"] = {"respect_robots_txt": False}
            logger.warning("robots.txt compliance disabled by --ignore-robots flag")

        if args.vision:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["use_vision_extraction"] = True

        if args.pdp:
            if "run" not in overrides:
                overrides["run"] = {}
            overrides["run"]["enable_pdp_analysis"] = True

        # Load config
        config = load_config(
            config_path=config_path,
            site_config_path=site_config_path,
            overrides=overrides,
        )

        if args.rescore_run:
            from ..judge.rescore import rescore_run

            destination, failed = await rescore_run(
                args.rescore_run,
                config,
                output=args.output,
                rescore_all=args.rescore_all,
                locale=args.locale,
                generate_pdf=args.pdf,
            )
            print(f"Reviewer queue saved to {destination / 'review-queue.html'}")
            return 1 if failed else 0

        configured_locale = config.site.locale
        if args.locale:
            config.site.locale = args.locale
        if args.auto_generate and args.queries:
            logger.error("Choose either --auto-generate or an explicit --queries file")
            return 1
        reasons: dict[str, str] = {}
        if args.queries:
            queries = load_queries(args.queries, language(config.site.locale))
        else:
            if not (args.site or args.url or args.config):
                logger.error("Specify a storefront with --site, --url or --config")
                return 1
            if not args.allow_internal:
                validate_url(str(config.site.url))
            # An explicit URL can switch market on the same host.
            use_pack = (
                args.site and not args.url and (not args.locale or args.locale == configured_locale)
            )
            pack = Path("data/queries") / f"{args.site}.json" if use_pack else None
            locale = args.locale or (configured_locale if args.config or not args.url else None)
            if not pack:
                match = matching_pack(str(config.site.url), locale)
                if match:
                    pack, config.site.locale = match
                    locale = config.site.locale
            queries = await storefront_baseline(
                config,
                pack,
                locale=locale,
                model_rank=args.auto_generate,
                reasons=reasons,
                limit=BASELINE_SIZE if not args.auto_generate else (args.max_queries or 26),
            )
        if not queries:
            logger.error("No queries found for this audit")
            return 1
        if args.max_queries and args.max_queries > 0:
            queries = queries[: args.max_queries]
        if args.auto_generate or (args.dry_run and args.output):
            output = Path(args.output or config.report.out_dir) / "generated_queries.json"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(
                    {"queries": [q.model_dump(mode="json") for q in queries]},
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            logger.info("Saved reusable queries to %s", output)
        if args.dry_run:
            print(f"{config.site.url} ({config.site.locale}) — {len(queries)} queries")
            for q in queries:
                reason = reasons.get(q.id, f"{args.queries} · explicit query")
                print(f"  [{q.lang}] {q.text}  ({reason})")
            return 0

        # Run audit
        records = await run_audit(
            config=config,
            queries=queries,
            output_dir=str(args.output) if args.output else None,
            resume=getattr(args, "resume", False),
            generate_pdf=getattr(args, "pdf", False),
        )

        # Print summary
        if records:
            scores = [r.judge.fqi for r in records if r.has_quality_score]
            logger.info("=" * 60)
            logger.info("AUDIT COMPLETE")
            logger.info("=" * 60)
            logger.info(f"Processed: {len(records)}/{len(queries)} queries")
            logger.info("Valid quality scores: %s/%s", len(scores), len(records))
            if scores:
                logger.info("Average FQI score: %.2f/5.00", sum(scores) / len(scores))
            logger.info(f"Results saved to: {config.report.out_dir}")
            logger.info("=" * 60)

            return 0
        else:
            logger.error("No queries were successfully processed")
            return 1

    except KeyboardInterrupt:
        logger.info("Audit interrupted by user")
        return 130

    except (ValueError, FileNotFoundError) as exc:
        logger.error("%s", exc)
        return 1

    except Exception as e:
        logger.error(f"Audit failed: {e}", exc_info=True)
        return 1


def main() -> None:
    """Main CLI entrypoint."""
    sys.exit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
