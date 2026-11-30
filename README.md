# AutoReply Multi Brand Engine

A configurable Instagram comment-reply engine with brand-specific prompts, retrieval-augmented generation (RAG), complaint routing, fallback responses, and knowledge-source integrations.

The public sample uses generic brand IDs and placeholder credentials, database identifiers, and knowledge data. It does not include production brand names, account IDs, or KMS content.

## Representative brand configurations

| Profile | Response approach | Knowledge source |
| --- | --- | --- |
| `brand_1` | Casual, warm replies with a consistent response structure and explicit fact-priority rules. | Configurable KMS/PostgreSQL integration; disabled in the sample configuration. |
| `brand_2` | Brand-aware replies grounded in retrieved website content. | A dedicated crawler collects and normalizes pages from a configured public website. |
| `brand_3` | Short Gen Z-style reactions switch to a more careful mode for questions, complaints, and sensitive topics. | Configurable KMS/PostgreSQL integration; disabled in the sample configuration. |

These are representative configurations, not the complete set of production brand policies.

Runtime prompts are written in Indonesian and preserve the decision rules, response branches, safety handling, RAG confidence behavior, and fallback paths represented by these approaches. Brand, product, account, and company-specific facts are replaced with configuration values or placeholders rather than removed from the prompt structure.

## Core capabilities

- Classifies comments and routes complaints, answerable questions, and fallback cases.
- Builds replies from the comment, caption, thread history, classification, and retrieved context.
- Applies `HARD_FACT_OVERRIDES` and pinned facts when verified rules must take precedence over retrieved context.
- Uses RAG confidence states to avoid unsupported product details and claims.
- Includes product-catalog validation hooks, replacement guidance, and post-generation sanitization hooks.
- Handles event/CTA context and prevents duplicate processing with caches and PostgreSQL advisory locks.
- Caches vector stores and incrementally refreshes embeddings when knowledge files change.
- Stores reporting and token-usage records using configurable database table identifiers.

## File structure

The tree below covers the application files included in this sample. Local virtual environments, private archives, generated vector stores, and `.env` files are excluded.

```text
.
|-- .dockerignore                         Excludes local, private, and generated files from Docker build context.
|-- .env.example                           Lists placeholder environment variables for local setup.
|-- .gitignore                             Excludes credentials, private data, generated files, and local environments from Git.
|-- app.py                                 Creates the Flask app and exposes the webhook endpoints.
|-- Dockerfile                             Builds the container image and starts the app with Gunicorn.
|-- gunicorn.conf.py                       Configures the Gunicorn application server.
|-- Procfile                               Declares the web process command for compatible hosting platforms.
|-- README.md                              Documents the project, setup, configuration, and privacy boundaries.
|-- requirements.txt                       Lists the Python runtime dependencies.
|-- webhook_alternative.txt                Gives sanitized instructions for configuring a public webhook callback.
|-- brands/
|   |-- brand_1/
|   |   |-- __init__.py                    Marks the profile directory as a Python package.
|   |   |-- config.yaml                    Defines placeholder account, RAG, database, limits, and profile metadata.
|   |   |-- prompts/
|   |   |   |-- __init__.py                Marks the profile prompt directory as a Python package.
|   |   |   |-- classifier_prompts.py      Builds the profile-specific comment classification prompt.
|   |   |   |-- comment_prompts.py         Builds replies using the structured casual style and configured facts.
|   |   |   `-- fallback_prompts.py        Builds fallback responses when normal handling needs escalation or lacks context.
|   |   `-- rag/
|   |       |-- faq.example.json           Shows the sanitized FAQ knowledge-entry format.
|   |       `-- pk.example.json            Shows the sanitized product-knowledge entry format.
|   |-- brand_2/
|   |   |-- __init__.py                    Marks the profile directory as a Python package.
|   |   |-- config.yaml                    Defines placeholder account, RAG, website sync, limits, and profile metadata.
|   |   |-- sync_website.py                Crawls configured pages and writes normalized FAQ and product knowledge JSON.
|   |   |-- prompts/
|   |   |   |-- __init__.py                Marks the profile prompt directory as a Python package.
|   |   |   |-- classifier_prompts.py      Classifies comments for the website-grounded profile.
|   |   |   |-- comment_prompts.py         Builds replies using crawled website facts and freshness safeguards.
|   |   |   `-- fallback_prompts.py        Builds website-profile fallback and human-verification responses.
|   |   `-- rag/
|   |       |-- faq.example.json           Shows the sanitized FAQ knowledge-entry format.
|   |       `-- pk.example.json            Shows the sanitized product-knowledge entry format.
|   `-- brand_3/
|       |-- __init__.py                    Marks the profile directory as a Python package.
|       |-- config.yaml                    Defines placeholder account, RAG, limits, and profile metadata.
|       |-- prompts/
|       |   |-- __init__.py                Marks the profile prompt directory as a Python package.
|       |   |-- classifier_prompts.py      Classifies comments and distinguishes reactions from serious requests.
|       |   |-- comment_prompts.py         Builds replies with separate Gen Z reaction and serious-response modes.
|       |   `-- fallback_prompts.py        Builds mode-aware fallback and human-verification responses.
|       `-- rag/
|           |-- faq.example.json           Shows the sanitized FAQ knowledge-entry format.
|           `-- pk.example.json            Shows the sanitized product-knowledge entry format.
|-- configs/
|   |-- account_mapping.yaml               Maps placeholder Instagram account IDs and aliases to profiles.
|   `-- holidays.json                      Provides the calendar dates used for holiday-aware response behavior.
|-- core/
|   |-- __init__.py                         Marks core as a Python package.
|   |-- bot_rules.py                       Defines shared response rules and selects conditional rule blocks.
|   |-- classifier_rules.py                Defines shared classification, CTA analysis, and CTA compliance behavior.
|   |-- config_loader.py                   Loads profile configuration, prompt files, and account mappings.
|   |-- engine_wrapper.py                  Wraps Gemini calls, retries, classification, and taxonomy normalization.
|   |-- extractor.py                       Extracts text and account/profile identifiers from incoming webhook data.
|   |-- faq_sync.py                        Syncs FAQ and product-knowledge data from configured sources to JSON.
|   |-- handler_loader.py                  Loads and caches profile-specific prompt handlers.
|   |-- processor.py                       Coordinates incoming events, gates, classification, guards, and reply routing.
|   `-- prompt_cache_service.py            Manages cached static prompt content for supported model requests.
`-- services/
    |-- .env.example                       Lists placeholder model and tracing variables for service-level local use.
    |-- __init__.py                         Marks services as a Python package.
    |-- check_comment_service.py           Reconciles recent Instagram comments and processes missed webhook events.
    |-- comment_service.py                 Handles standard comment replies, validation, and response logging.
    |-- complaint_service.py               Routes complaint-classified comments through complaint handling.
    |-- database_service.py                Provides PostgreSQL locking and BigQuery logging/query helpers.
    |-- fallback_service.py                Handles fallback, no-context, and human-verification response paths.
    |-- ig_api.py                           Wraps Instagram Graph API requests.
    |-- interaction_service.py              Handles comment interactions and follow-up actions.
    |-- limiter_service.py                 Enforces per-profile reply limits.
    |-- product_catalog_service.py         Builds and validates product-catalog signals and configured overrides.
    |-- rag_service.py                     Loads knowledge files, vector stores, and retrieval results.
    `-- utils/
        |-- __init__.py                     Marks utility modules as a Python package.
        |-- agency_checker.py              Checks whether an incoming interaction requires agency handoff.
        |-- email_alert.py                 Sends configured operational email alerts.
        |-- kms_extract.py                 Extracts structured knowledge from configured KMS content.
        |-- parse_timestamp.py             Parses and normalizes timestamps from source data.
        |-- product_detection.py           Detects product mentions and related signals in text.
        |-- text_processing.py             Provides shared text normalization, question splitting, and matching helpers.
        |-- time_diff.py                   Calculates time differences used by processing rules.
        `-- translate.py                   Provides translation helpers for supported text flows.
```

## Local setup

1. Create a virtual environment and install dependencies:

   ```bash
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env` and replace placeholders with authorized development credentials.
3. Configure the placeholder account IDs, PostgreSQL KMS queries, BigQuery tables, and authorized website URL for an environment you control. The crawler's base, FAQ, and seed URLs are defined in `brands/brand_2/sync_website.py`.
4. Add empty or approved knowledge files under each profile's `rag/` directory, then run:

   ```bash
   python app.py
   ```

The checked-in configuration is intentionally non-production: account checks are disabled, knowledge files are empty, and database identifiers are placeholders.

## Configuration and privacy

- Never commit `.env`, service-account files, generated vector stores, production account mappings, or internal knowledge exports.
- Database names are supplied through environment variables such as `BQ_QUESTION_TABLE`, `BQ_TOKEN_TABLE`, and `PRODUCT_CATALOG_BQ_TABLE`.
- KMS SQL is disabled in the sample profiles until approved table names and queries are configured.
- The crawler URL constants use `https://example.com`; replace them with URLs you are authorized to crawl before running the sync script.
- Per-profile reply limits are configured under `limits` (`unlimited`, `per_post`, or `per_day`); the samples default to unlimited.
- Product status, alias, and replacement overrides are configured under `product_catalog_overrides`; sample values are empty.
- Keep hard facts generic in public examples. Store real verified facts only in authorized private configuration.
