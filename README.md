# 📄 site2md

<div align="center">

[![Tests](./docs/tests.svg)](https://github.com/CamiloMartinezM/site2md/actions/workflows/checks.yml)
[![Coverage](./docs/coverage.svg)](https://github.com/CamiloMartinezM/site2md/actions/workflows/coverage.yml)
[![Version](https://img.shields.io/badge/version-0.8.0-blue.svg)](docs/release-0.8.0.md)
![Python](https://img.shields.io/badge/python-3.10+-brightgreen.svg)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**HTML to Markdown Converter** ✨

*Convert a local HTML tree or bounded remote web content into a Markdown document for LLM ingestion, offline reading, or archiving.*

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/benchmark-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/benchmark-light.svg">
  <img alt="Install size and extraction time for five tools. The site2md executable had the smallest install at 27.2 MB and averaged 264 ms." src="docs/benchmark-light.svg">
</picture>

*Install size and time to extract the 250 countries from a local copy of [Scrape This Site's countries page](https://www.scrapethissite.com/pages/simple/) as JSON, for each tool as its project ships it, without a browser. [Details](BENCHMARKS.md#results "Windows 11 benchmark with the site2md v0.6.0 executable").*

[Installation](#-installation) • [Features](#-features) • [Usage](#-usage) • [Remote modes](#choose-a-remote-mode) • [Examples](#-examples) • [Benchmarks](#-benchmarks)

See how the GitHub repo [movie2subs](https://github.com/CamiloMartinezM/movie2subs) uses site2md to [read movie listings](#how-the-github-repo-movie2subs-uses-site2md).

</div>

## 📦 Installation

### Python package

Activate a **Python 3.10+** virtual environment and install the [v0.8.0 release](https://github.com/CamiloMartinezM/site2md/releases/tag/v0.8.0) from GitHub.

```sh
python -m pip install https://github.com/CamiloMartinezM/site2md/archive/refs/tags/v0.8.0.tar.gz
site2md --version
```

This installs the CLI, the Python API and their [dependencies](pyproject.toml). From a local checkout, you can run `python -m pip install .` instead.

### Standalone CLI

Choose an x86-64 build from the [release assets](https://github.com/CamiloMartinezM/site2md/releases/latest). Both include Python and have checksums in `SHA256SUMS`.

- **Windows** — download `site2md-0.8.0-windows-x86_64.zip`.
- **Linux** (glibc 2.35+) — download `site2md-0.8.0-linux-x86_64.tar.gz`.

Unpack the archive, keep the executable beside its `_internal` folder, and add the unpacked directory to your `PATH`. Run `site2md --version` to check the installation. On macOS, use the Python package.

## ✨ Features

- [Combine local HTML files or linked pages](#build-markdown) into one Markdown document.
- [Capture content added by JavaScript](#read-a-page-that-a-script-fills-in) with an installed browser.
- [Extract JSON from saved Markdown](#extract-structured-data) with source locations for each record.
- [Read HTML directly in Python](#extract-from-html-in-python) to access attributes that disappear during conversion.

## 🚀 Usage

### Build Markdown

```sh
site2md build https://example.com/ --output page.md
site2md build ./html --output manual.md
```

Pass a folder to combine its UTF-8 `.html` files, starting with the root `index.html` if present. Pass a URL to convert a remote page and resolve its relative links. Each page starts with a source comment.

Give `--output` a filename in an existing directory, or omit it to write `complete_manual.md`. A build replaces the file only after the new document is complete. Use `--no-progress` to hide the progress bar.

The converter preserves TeX and recovers formulas from supported KaTeX, MathJax and MathML markup. It keeps unsupported MathML as `<math>`. Formulas drawn only as SVG paths have no text to recover.

### Choose a remote mode

| Mode | Pages included |
| --- | --- |
| `page` (default) | Just the requested page. |
| `follow` | The entry page and one hop of same-origin links matching a CSS selector. |
| `site` | Same-origin pages discovered breadth first, up to the page and depth limits. |

```sh
# Follow up to three exercise links. The entry page counts toward the limit.
site2md build https://www.scrapethissite.com/pages/ --mode follow \
  --follow-selector "h3 a[href]" --max-pages 4 --output exercises.md

# Include the entry page and up to two levels of links.
site2md build https://www.scrapethissite.com/pages/ --mode site \
  --max-depth 2 --max-pages 10 --output site.md
```

In `follow` mode, repeat `--follow-selector` to match additional links. In `site` mode, the default depth is 3. Discovery skips `nofollow` links. Use `--include-query` to include URLs with query strings.

Remote builds default to 25 MiB per page. `follow` and `site` also default to 50 pages and 250 MiB in total. They check `robots.txt` before fetching child pages and wait at least one second between child requests.

If a child page fails or the crawl reaches a limit, `build` still saves the pages it converted. Use `--keep-temp` to inspect the downloaded pages and `index.json`.

See the [traversal policy](docs/traversal-policy.md) for redirects, limits and failure handling. Only automate access where the site permits it.

### Read a page that a script fills in

By default, site2md converts the HTML sent by the server. In page mode, `--browser` runs JavaScript using your installed copy of Chrome, Edge or Chromium. Set `SITE2MD_BROWSER` to select a specific executable.

```sh
site2md build "https://www.scrapethissite.com/pages/ajax-javascript/#2015" \
  --browser --wait-for "table tbody tr" --output films.md
```

`--wait-for` captures the page as soon as the CSS selector matches. If it never matches, the build fails after 30 seconds. The browser uses a temporary profile by default and can load resources from other sites.

### Read a page that only signed-in visitors get

Start the same browser with `--user-data-dir=FOLDER`, sign in, then close it. Pass that existing folder to `site2md build URL --browser --browser-profile FOLDER`. Use a dedicated profile and keep it private. The browser saves session data there, and site2md leaves the folder in place.

## 💡 Examples

### Extract structured data

This command saves the [Scrape This Site practice page](https://www.scrapethissite.com/pages/simple/) as Markdown. The built-in countries Extractor then reads that Markdown and writes a JSON array to `countries.json`.

```sh
site2md build https://www.scrapethissite.com/pages/simple/ --output countries.md \
  --extract site2md.scrapethissite.countries --values-only --extract-output countries.json
```

Each record includes the country name, capital, population and area.

```json
{"name": "Andorra", "capital": "Andorra la Vella", "population": 84000, "area_km2": 468.0}
```

The Markdown stays on disk even if extraction fails. To get the full result with source locations and diagnostics, run the Extractor on the saved file without `--values-only`.

```sh
site2md extract site2md.scrapethissite.countries countries.md --output result.json
```

Omit the JSON output path to print the result to standard output. Run `site2md extractors` to list installed Extractors. They run Python code in your process, so install only providers you trust.

### Extract from HTML in Python

`extract_html` passes the original page to your function as an `HtmlPage`. This example pairs each exercise title with its link without creating a Markdown file.

```python
from site2md.html import HtmlPage, extract_html


def exercises(page: HtmlPage) -> list[tuple[str, str | None]]:
    """Pair each exercise title with its link in page order.

    Args:
        page: The exercise index.

    Returns:
        list[tuple[str, str | None]]: Titles with resolved URLs, or None for unusable links.
    """
    return [(link.get_text(strip=True), url) for link, url in page.links("h3 a")]


print(extract_html("https://www.scrapethissite.com/pages/", exercises))
```

`extract_html` fetches one HTTP(S) page into memory. It rejects redirects and runs no JavaScript. The [v0.8.0 notes](docs/release-0.8.0.md) cover size limits, timeouts and errors.

Access the Beautiful Soup tree through `page.soup`. Use `page.text("h3", within=card)` and `page.first_url(within=card)` to keep a title and link together. Links resolve without a request and can point to another host.

### How the GitHub repo [movie2subs](https://github.com/CamiloMartinezM/movie2subs) uses site2md

The subtitle downloader uses `extract_html` to fetch YIFY pages. Its [extractors](https://github.com/CamiloMartinezM/movie2subs/blob/v2.0.0/src/movie2subs/extractors.py) keep each title, year and IMDb ID together. When a search returns both *Dune* (1984) and *Dune* (2021), `subs "Dune" --year 1984` can pick the right film and [download its subtitles](https://github.com/CamiloMartinezM/movie2subs/blob/v2.0.0/src/movie2subs/yify.py).

## 📊 Benchmarks

The chart compares the site2md v0.6.0 executable with MarkItDown, pandoc, Scrapling and crawl4ai on Windows 11. The [benchmark report](BENCHMARKS.md) includes the Python package, the versions measured, the methodology and the raw results.

## 📚 Reference

- Run `site2md build --help` or `site2md extract --help` for all options.
- [Write an Extractor](docs/extractor-providers.md) or [load a provider with the standalone CLI](docs/extractor-providers.md#using-a-provider-with-the-executable).
- [Release history](https://github.com/CamiloMartinezM/site2md/releases).

## 🤝 Contributing

### Development install

From the repository root, activate a **Python 3.14** virtual environment. The [development dependencies](requirements-dev.txt) include the benchmark tools and the executable build tools.

```sh
python -m pip install -e . -r requirements-dev.txt
ruff check .
ruff format --check .
mypy .
pyright
python -m unittest discover -s tests
```

See the [coding standards](CODING_STANDARDS.md) before submitting a pull request. [Open an issue](https://github.com/CamiloMartinezM/site2md/issues) to report a bug or suggest a feature.

---

## 📜 License

This project is licensed under the [MIT License](LICENSE).

---

## ⚖️ Disclaimer

This tool is for educational and personal archiving purposes. Please respect copyright laws and the terms of service of the websites you download from.

---

<div align="center">

If this tool helped you, consider giving it a ⭐ on [GitHub](https://github.com/CamiloMartinezM/site2md)

</div>
