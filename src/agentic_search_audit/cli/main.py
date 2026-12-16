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
from ..core.types import Query, QueryOrigin
from ..generators.query_gen import QueryGenerator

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


def load_queries(queries_path: Path) -> list[Query]:
    """Load queries from JSON file.

    Args:
        queries_path: Path to queries JSON file

    Returns:
        List of Query objects
    """
    with open(queries_path, encoding="utf-8") as f:
        data = json.load(f)

    queries = []
    if isinstance(data, list):
        # List of query objects or strings
        for i, item in enumerate(data, 1):
            if isinstance(item, str):
                queries.append(
                    Query(
                        id=f"q{i:03d}",
                        text=item,
                        origin=QueryOrigin.PREDEFINED,
                    )
                )
            elif isinstance(item, dict):
                queries.append(Query(**item))
    elif isinstance(data, dict) and "queries" in data:
        # Object with queries array
        for i, item in enumerate(data["queries"], 1):
            if isinstance(item, str):
                queries.append(
                    Query(
                        id=f"q{i:03d}",
                        text=item,
                        origin=QueryOrigin.PREDEFINED,
                    )
                )
            elif isinstance(item, dict):
                queries.append(Query(**item))

    return queries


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
        help="Auto-generate queries from homepage using LLM (requires --url)",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate queries but don't run audit (useful with --auto-generate)",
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

            # Load queries for both sites
            comparison_name = f"comparison_{site_a_name}_{site_b_name}.json"
            queries_a_path = Path("data") / "queries" / comparison_name
            if not queries_a_path.exists():
                # Try reverse order
                reverse_name = f"comparison_{site_b_name}_{site_a_name}.json"
                queries_a_path = Path("data") / "queries" / reverse_name
            if not queries_a_path.exists():
                # Fall back to individual query files
                queries_a_path = Path("data") / "queries" / f"{site_a_name}.json"

            queries_b_path = Path("data") / "queries" / f"{site_b_name}.json"

            if not queries_a_path.exists():
                logger.error(f"Queries file not found: {queries_a_path}")
                return 1

            queries_a = load_queries(queries_a_path)
            if queries_b_path.exists():
                queries_b = load_queries(queries_b_path)
            else:
                queries_b = queries_a  # Use same queries for both sites

            # Find shared queries
            shared = find_shared_queries(queries_a, queries_b)
            if not shared:
                logger.error("No shared queries found between the two sites")
                return 1

            logger.info(f"Found {len(shared)} shared queries for comparison")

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

            # Run audits for both sites
            shared_query_objs = [
                Query(id=f"q{i:03d}", text=q, origin=QueryOrigin.PREDEFINED)
                for i, q in enumerate(shared, 1)
            ]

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

            overrides["site"] = {"url": args.url}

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

        # Handle query generation or loading
        queries: list[Query] = []

        if args.auto_generate:
            if not args.url:
                logger.error("--auto-generate requires --url to be specified")
                return 1

            logger.info("Auto-generating queries from homepage...")

            # Validate URL before fetching (double-check even if already validated above)
            site_url = str(config.site.url)
            if not args.allow_internal:
                try:
                    validate_url(site_url)
                except ValueError as e:
                    logger.error(str(e))
                    return 1

            # Fetch homepage HTML
            import aiohttp

            async with aiohttp.ClientSession() as session:
                async with session.get(site_url) as response:
                    if response.status != 200:
                        logger.error(f"Failed to fetch homepage: HTTP {response.status}")
                        return 1
                    homepage_html = await response.text()

            # Generate queries
            generator = QueryGenerator(config.llm)
            queries = await generator.generate_from_html(homepage_html)

            if not queries:
                logger.error("Failed to generate queries")
                return 1

            logger.info(f"Generated {len(queries)} queries")

            # Limit queries if --max-queries is set
            if args.max_queries is not None and args.max_queries > 0:
                queries = queries[: args.max_queries]
                logger.info(f"Limited to {len(queries)} queries (--max-queries {args.max_queries})")

            # Save generated queries
            output_dir = args.output or Path(config.report.out_dir)
            output_dir = Path(output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            queries_output = output_dir / "generated_queries.json"
            generator.save_queries(queries, str(queries_output))
            logger.info(f"Saved generated queries to {queries_output}")

            # If dry-run, just print queries and exit
            if args.dry_run:
                logger.info("Dry run mode - queries generated but audit not run")
                print("\nGenerated Queries:")
                print("-" * 40)
                for q in queries:
                    print(f"  [{q.id}] {q.text}")
                return 0

        else:
            # Determine queries path
            queries_path = args.queries
            if not queries_path:
                if args.site:
                    queries_path = Path("data") / "queries" / f"{args.site}.json"
                else:
                    logger.error("--queries is required when --site is not specified")
                    return 1

            if not queries_path.exists():
                logger.error(f"Queries file not found: {queries_path}")
                return 1

            # Load queries
            queries = load_queries(queries_path)
            if not queries:
                logger.error("No queries found in file")
                return 1

            logger.info(f"Loaded {len(queries)} queries")

            # Limit queries if --max-queries is set
            if args.max_queries is not None and args.max_queries > 0:
                queries = queries[: args.max_queries]
                logger.info(f"Limited to {len(queries)} queries (--max-queries {args.max_queries})")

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

    except Exception as e:
        logger.error(f"Audit failed: {e}", exc_info=True)
        return 1


def main() -> None:
    """Main CLI entrypoint."""
    sys.exit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
