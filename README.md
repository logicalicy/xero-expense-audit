# xero-expense-audit

> **Disclaimer:** This tool is provided "as is", without warranty of any kind,
> express or implied. Use at your own risk. The author(s) accept no liability for
> any damages, data loss, or incorrect financial transactions resulting from the
> use of this software. Always verify changes in Xero before approving. This is
> not a substitute for professional accounting advice.

A CLI tool that validates Xero bills and bank transactions, flags missing or incorrect fields, and queues suggested corrections for interactive review. Most fixes are deterministic. AI can read receipt images, extract line descriptions and infer expense categories.

Project overview (blog): https://blog.mariohayashi.com/p/using-ai-to-make-xero-expense-auditing

## Prerequisites

- Python 3.12+
- A [Xero OAuth 2.0 app](https://developer.xero.com/app/manage/) (Web App type)
- An OpenAI or Anthropic API key for AI assistance

## Setup

```bash
# Install dependencies.
uv sync

# Copy and fill in environment variables.
cp .env.example .env
# Edit .env with your Xero credentials and AI provider key.

# Authenticate with Xero (opens browser).
uv run audit.py setup-auth
```

### AI provider

Set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` in `.env`. With both keys set, the
audit uses Anthropic by default. Set `XERO_AUDIT_AI_PROVIDER=openai` to select
OpenAI explicitly. Models for text and receipt images are set in `config/ai.yaml`.

## Commands

| Command                                         | Description                                                     |
| ----------------------------------------------- | --------------------------------------------------------------- |
| `uv run audit.py run`                           | Fetch bills from Xero, validate, flag issues, queue corrections |
| `uv run audit.py run --auto-correct`            | Same as above, but auto-fix where strategy chains succeed       |
| `uv run audit.py run --fix-suppliers`           | Infer and set missing supplier default accounts                 |
| `uv run audit.py review`                        | Interactively review queued corrections (approve/reject/skip)   |
| `uv run audit.py status`                        | Show queue summary                                              |
| `uv run audit.py clear`                         | Remove approved items from the queue                            |
| `uv run audit.py fix-bill`                      | Fix a single bill interactively                                 |
| `uv run audit.py fix-next-bill`                 | Loop through fixable bills one at a time                        |
| `uv run audit.py mark-as-director-loan-payment` | Mark authorised bills as paid from Director Loan Account        |
| `uv run audit.py director-loan-balance`         | Show Director Loan Account balance summary                      |
| `uv run audit.py setup-auth`                    | One-time OAuth 2.0 browser login                                |
| `uv run audit.py skip`                          | Add an exception (skip a bill from future audits)               |
| `uv run audit.py exceptions`                    | List current exceptions                                         |

## How AI is used

Most validation and correction is deterministic. The audit uses the configured
provider when it needs to interpret a receipt or suggest a correction.

1. **Validation** — configurable rules check for missing fields, invalid tax rates, duplicates, and amount anomalies (`config/rules.yaml`).
2. **Strategy chains** — each issue type has an ordered chain of fix strategies (copy bill date, read supplier defaults, look up tax mappings, convert FX via ECB rates).
3. **AI assistance** — the provider receives relevant bill details, receipt images or locally extracted PDF text. Use `uv run audit.py run --no-ai` to skip AI triage.

AI suggestions always go through the review queue unless you explicitly pass `--auto-correct`.

## Configuration

| File                      | Purpose                                                                        |
| ------------------------- | ------------------------------------------------------------------------------ |
| `config/xero.config.json` | Auto-correct strategy chains, account-to-tax mappings, supplier audit settings |
| `config/rules.yaml`       | Validation thresholds (duplicate window, FX deviation, account code ranges)    |
| `config/ai.yaml`          | Model selection and confidence thresholds                                      |
| `.env`                    | API credentials and behaviour flags                                            |

### Currency conversion

Set `BASE_CURRENCY` in `.env` to match your Xero organisation. In
`config/xero.config.json`, `fx.include_evidence` defaults to `true`. After a
successful bill update, the audit attaches the ECB rate CSV and adds a Xero
history note. The `review`, `fix-bill` and `fix-next-bill` commands accept
`--with-fx-evidence` and `--no-fx-evidence` to override that setting.

`fx.force_no_tax` defaults to `false`. Enable it to also set the bill-wide
line amount type to `NoTax` when the FX strategy converts a foreign amount or
corrects tax on an already converted bill. Review your organisation's tax
settings before applying FX corrections.

## License

MIT. This software is provided without warranty. Use at your own risk.
