# Bill Negotiator

A personal agent that lives on a [Fly.io Sprite](https://sprites.dev), remembers
every bill you record, detects silent price increases across months, and builds
your negotiation case from that history.

Built during **Fly.io Hack-mas 2026** (26 December 2026 to 1 January 2027).

**Live demo:** https://hackmas-research-camcu.sprites.app

## The problem

Bills creep. Internet, electricity, streaming, gym: each rise is small enough
to ignore, and a year later you are paying 35% more with no evidence to argue
with. Bill Negotiator keeps the evidence.

## What it does

- **Paste a bill.** Paste the text of a bill email or receipt and the agent
  reads the provider, month and amount itself, then records it.
- **Record manually.** Provider, month (calendar picker), amount.
- **Agent review.** On every load the agent checks all providers on its own,
  flags what needs negotiating now, marks anomalies (a jump far above your
  typical jump), forecasts next month from average growth, and totals what
  you have saved so far.
- **Negotiation case.** History chart, months remembered, change since you
  started and last month, plus a ready-to-send script built from your actual
  numbers.
- **Learns from outcomes.** Record what you argued and whether it worked.
  Failed arguments are never suggested twice.
- **Memory proof.** A live status line probes the connector and reports the
  index, record count, and that no key lives in the Sprite.
- **Resilient.** Local disk first, Pinecone second. If the connector is
  unreachable the agent keeps working in local-only mode and says so.
- **Languages.** English, Español, 日本語, plus a Santa mode toggle for
  Hack-mas.

## How it runs on a Sprite

One Python file, standard library only. No dependencies to install.

- The agent runs as a Sprite service on port 8080 with a public URL.
- Bills and negotiation outcomes persist in SQLite on the Sprite disk, so
  memory survives sleep and restart.
- Semantic memory lives in Pinecone (index `bill-memory`, embedded with
  `multilingual-e5-large`), reached **only through the Sprites connector
  gateway**. The agent discovers the gateway at startup from
  `http://sprite.internal/v1/gateway/list`; the Pinecone credential is held by
  the gateway and never enters the Sprite or this code.

## Run it yourself

1. Create a Sprite and add a Pinecone connector in the Sprites dashboard.
2. Create a Pinecone index named `bill-memory` (dimension 1024, cosine), or
   let the agent use an existing one with that name.
3. Copy `app.py` into the Sprite and run it:

   ```sh
   python3 app.py
   ```

   It listens on port 8080. Register it as a service so it restarts and gets
   a URL:

   ```sh
   sprite-env services create http --cmd "python3 /home/sprite/bill-agent/app.py" --http-port 8080
   ```

   Without a Pinecone connector the agent still runs in local-only mode.

## Endpoints

| Route | What it does |
| --- | --- |
| `GET /` | Demo page |
| `GET /health` | Liveness |
| `GET /review` | Agent review across all providers |
| `GET /memory-status` | Connector proof and record counts |
| `GET /bills` | Recorded bills |
| `POST /parse` | Read provider, month, amount from pasted bill text |
| `POST /bill` | Record a bill locally and in Pinecone |
| `POST /negotiate` | Analysis, script, history, recalled memory |
| `POST /outcome` | Record a negotiation outcome |

## Honest notes

- The demo history (Internet bills, October 2026 to February 2027) is demo
  data loaded to show the agent reasoning, not real bills.
- Bill parsing is a local text parser, not an LLM call. It handles English
  and Indonesian month names and common providers, and reports when it cannot
  find an amount instead of guessing.
- The negotiation script is generated from your numbers with templates, so it
  never invents a figure.

## License

MIT
