# BookRAG - private document Q&A with login

Ask questions about your own PDFs and images and get answers with sources. Everything runs on your own hardware: local models through Ollama, no cloud and no API keys.

## What it does

- **Local models**: Ollama chat model (`granite4.2:3b` by default) and `nomic-embed-text` for embeddings.
- **Reads real documents**: PDFs with layout and tables (Docling), scanned pages and JPG/PNG images (Tesseract OCR), with a plain PyPDF fallback.
- **Accounts**: login with admin-created users. Each user sees, searches and deletes only their own documents.
- **Saved chats**: every user has a chat history. Switch chats freely; an answer keeps generating in the background and is saved.
- **Admin tools**: create and delete users, read any user's chats (read-only) and delete them.
- **Document or general chat**: answer from your files, or chat normally with the model.
- **Web UI**: one static page behind nginx (upload, document list, chat list, Markdown answers, sources).
- **Async ingestion**: uploads go through RabbitMQ to a background worker; Redis caches repeated questions.

## Architecture

```
Browser -> nginx (UI) -> FastAPI -> pgvector search (PostgreSQL) -> Ollama LLM -> answer + sources
                            |  \-> Redis (answer cache)
                            \-> users, chats, messages (PostgreSQL)

Upload -> FastAPI -> RabbitMQ -> worker (Docling / Tesseract -> chunks -> embeddings) -> PostgreSQL
```

The API and the worker run in one pod (they share the upload folder).

## Quick start (Docker Compose, local)

Requirements: Docker with Compose, Python 3.11+.

```bash
git clone https://github.com/manish-joshi1/BookRAG.git
cd BookRAG
cp env_template.txt .env
# edit .env: set ADMIN_USERNAME, ADMIN_PASSWORD (first admin) and a long random JWT_SECRET

docker compose up -d
docker compose exec ollama ollama pull granite4.2:3b
docker compose exec ollama ollama pull nomic-embed-text

python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python3 -m app.main                                  # API on http://localhost:8000 (docs at /docs)
PYTHONPATH=. python3 workers/ingestion_worker.py     # second terminal
```

Docling and Tesseract are optional locally: without them PDFs fall back to PyPDF and images are rejected. The Docker image has both.

## Deploy on Kubernetes / Rancher (k3s)

Build and push the image to your own registry, then create the deployments (Postgres with pgvector, Redis, RabbitMQ, Ollama, the API+worker pod and an nginx UI).

```bash
docker build -t ghcr.io/manish-joshi1/bookrag:latest .
docker push ghcr.io/manish-joshi1/bookrag:latest

kubectl -n bookrag create secret generic bookrag-login \
  --from-literal=ADMIN_USERNAME=admin \
  --from-literal=ADMIN_PASSWORD='<choose a password>' \
  --from-literal=JWT_SECRET="$(head -c 32 /dev/urandom | base64 | tr -dc A-Za-z0-9)"
kubectl -n bookrag set env deploy/bookrag -c api --from=secret/bookrag-login
kubectl -n bookrag rollout restart deploy/bookrag
```

The first admin is created from `bookrag-login` only when the users table is empty.

Sizing: a 3B model needs about 3-4 GB of RAM plus Postgres and the rest, so plan for 8 GB or more. Answers on CPU take tens of seconds to minutes. More RAM or a GPU makes a large difference.

## API

All endpoints except `/health` and `/auth/login` need `Authorization: Bearer <token>`.

| Method | Path | Purpose |
|---|---|---|
| POST | `/auth/login` | `{username, password}` -> `{token, user}` |
| GET | `/auth/me` | current user |
| POST | `/auth/password` | change own password |
| POST | `/documents` | upload a PDF, JPG or PNG (multipart `file`) |
| GET | `/documents` | list your documents |
| DELETE | `/documents/{id}` | delete one of your documents |
| POST | `/query` | one-shot question over your documents |
| GET / POST | `/chats` | list / create your chats |
| GET | `/chats/{id}/messages` | messages (and whether an answer is still running) |
| POST | `/chats/{id}/ask` | `{query, use_docs, document_ids}`; streams the answer |
| DELETE | `/chats/{id}` | delete a chat |
| GET / POST | `/admin/users` | admin: list / create users |
| DELETE | `/admin/users/{id}` | admin: delete a user with their documents and chats |
| GET | `/admin/users/{id}/chats` | admin: list a user's chats |
| GET / DELETE | `/admin/chats/{id}` | admin: read / delete any chat |
| GET | `/health` | health check |

## Configuration

Environment variables (`.env` locally, ConfigMap/Secret on Kubernetes). See `env_template.txt`.

| Variable | Meaning |
|---|---|
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | first admin, created only when there are no users |
| `JWT_SECRET` | signing key for login tokens (set a long random value) |
| `TOKEN_HOURS` | login lifetime, default 72 |
| `MODEL_NAME`, `EMBEDDING_MODEL` | Ollama models |
| `MAX_TOKENS` | maximum answer length |
| `CHUNK_SIZE`, `CHUNK_OVERLAP` | how documents are split |
| `MAX_FILE_SIZE_MB` | upload limit |
| `POSTGRES_*`, `REDIS_*`, `RABBITMQ_URL`, `OLLAMA_BASE_URL` | service connections |

## Project layout

```
app/                 FastAPI app: main.py, auth.py, chat_routes.py, db.py, config.py, services/
parser/              Docling runner
workers/             background ingestion worker
Dockerfile, docker-compose.yml, env_template.txt, ask.sh
```

## Security notes

- Traffic is plain HTTP by default, so passwords travel unencrypted. Put HTTPS in front before using it beyond a trusted network.
- Admins can read every user's chats. Tell your users.
- Chats and documents are stored unencrypted in PostgreSQL.
- Login attempts are throttled (5 failures per 5 minutes per user and address).
- Set a strong `JWT_SECRET` and change the default database and RabbitMQ passwords.
