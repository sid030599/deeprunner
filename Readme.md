## Distributed Document Search Service – Architecture & Readiness

### 1. Overview

This document describes the architecture, data flows, production-readiness considerations, and future evolution of the distributed document search service implemented in this repository. The current prototype uses Django + DRF, PostgreSQL with full-text search, and a simple in-memory cache, and is intentionally designed so it can evolve to an Elasticsearch-based architecture at larger scale.

---

## 2. High-Level System Architecture

### 2.1 Component Diagram

```text
Clients (Postman, UI, other services)
        |
        |  HTTPS / REST
        v
+---------------------------+
|  API / Ingestion Service  |  Django + DRF
|  - /documents CRUD        |
|  - /documents/search      |
|  - /health                |
+-------------+-------------+
              |
              |  Synchronous writes
              v
+-------------+-------------+
|   PostgreSQL (System of   |
|   Record + FTS for proto) |
+-------------+-------------+
              |
              |  (Future) change events
              v
+-------------+-------------+       +----------------------+
|  Message Queue (Kafka /   | ----> | Indexer Service      |
|  SQS / PubSub)            |       | - consumes events    |
+-------------+-------------+       | - updates ES index   |
                                      +----------+-----------+
                                                 |
                                                 |  Search queries
                                                 v
                                      +----------+-----------+
                                      |   Elasticsearch      |
                                      |   - full-text search|
                                      |   - relevance rank  |
                                      +---------------------+
```

### 2.2 Responsibilities

- **API / Ingestion Service (Django)**:
  - Exposes REST API for document ingestion and search.
  - Enforces multi-tenancy, basic rate limiting, and validation.
  - Writes documents to PostgreSQL (system of record).
  - In the future, publishes document change events to a message queue.

- **PostgreSQL**:
  - Primary system of record (SoR) for documents and tenants.
  - Prototype search engine via PostgreSQL full-text search (FTS).
  - Stores all document content, metadata, and timestamps.

- **Message Queue (future)**:
  - Decouples ingestion from indexing.
  - Buffers document change events and smooths write bursts.
  - Supports retry, dead-letter queues, and back-pressure.

- **Indexer Service (future)**:
  - Stateless worker(s) that consume events from the queue.
  - Transforms and upserts documents into Elasticsearch.
  - Handles reindex operations and schema changes.

- **Elasticsearch (future)**:
  - Dedicated search engine for sub-second search across tens of millions of documents.
  - Provides full-text search, relevance scoring, faceting, aggregations, and fuzzy matching.

---

## 3. Data Flow Diagrams

### 3.1 Indexing Flow (Current Prototype – PostgreSQL)

```text
Client
  |
  | POST /documents (title, content, tenant context)
  v
API Service (Django)
  - Resolve tenant_id from ?tenant= or X-Tenant-ID
  - Inject tenant_id into payload
  - Validate request
  v
PostgreSQL
  - Insert into documents_document
  - Maintain FTS index (GIN) over title + content
```

### 3.2 Search Flow (Current Prototype – PostgreSQL FTS)

```text
Client
  |
  | GET /documents/search?q=...&tenant=...
  v
API Service (Django)
  - Resolve tenant_id
  - Enforce per-tenant rate limit (cache)
  - Build FTS query (SearchVector, SearchQuery, SearchRank)
  v
PostgreSQL
  - Filter documents by tenant_id
  - Rank by FTS score and updated_at
  - Return top 100 hits
```

### 3.3 Future Indexing Flow (PostgreSQL + Elasticsearch)

```text
Client
  |
  | POST /documents
  v
API / Ingestion Service
  - Write to PostgreSQL (transactional)
  - Publish DocumentCreated/Updated/Deleted event
  v
Message Queue (Kafka / SQS)
  v
Indexer Service
  - Consume events
  - Upsert documents into Elasticsearch index
  v
Elasticsearch
  - Document becomes searchable (eventual consistency)
```

### 3.4 Future Search Flow (Elasticsearch)

```text
Client
  |
  | GET /documents/search?q=...&tenant=...
  v
API / Search Service
  - AuthN/AuthZ
  - Resolve tenant_id
  - Enforce rate limits (edge / gateway)
  - Build ES query (multi_match + filters)
  v
Elasticsearch
  - Filter by tenant_id
  - Compute relevance (BM25 + boosts)
  - Return ranked results with highlights/facets
```

---

## 4. Database / Storage Strategy

### 4.1 Current Prototype (PostgreSQL-Centric)

- **PostgreSQL**
  - Table `documents_document (id, tenant_id, title, content, created_at, updated_at)`.
  - Indexes:
    - B-tree index on `(tenant_id, title)` for tenant-specific lookups.
    - GIN FTS index on `to_tsvector('english', title || ' ' || content)` for search.
  - Benefits:
    - Single source of truth.
    - Strong consistency (writes and searches are in the same transactionally consistent store).
    - Simplified operations for the prototype.

- **Search Engine**
  - Implemented using `django.contrib.postgres.search`:
    - `SearchVector` (weighted `A` for title, `B` for content).
    - `SearchQuery` for user queries.
    - `SearchRank` for relevance scoring.

- **Cache**
  - In-memory `LocMemCache` for:
    - Per-tenant rate limiting.
    - Can be replaced by Redis for multi-instance deployments.

### 4.2 Future Architecture (PostgreSQL + Elasticsearch)

- **PostgreSQL** remains SoR:
  - Holds authoritative document data.
  - Used for transactional queries and administrative reporting.
  - Can be horizontally scaled using read replicas and partitioning (e.g., by tenant or time).

- **Elasticsearch** as search tier:
  - Primary engine for full-text search and analytics.
  - Index-per-environment (e.g., `docs-prod`) with:
    - Fields: `id`, `tenant_id`, `title`, `content`, `created_at`, `updated_at`, metadata.
    - Analyzers: language-specific, custom tokenization, synonyms, n-grams.
  - Scaling:
    - Sharding across nodes to handle tens/hundreds of millions of documents.
    - Replicas for HA and read throughput.

- **Message Queue**
  - Provides asynchronous, ordered stream of document changes.
  - Supports back-pressure and retries during downstream outages.

---

## 5. API Design

### 5.1 Endpoints

- **POST `/documents`**
  - Purpose: Index a new document for a tenant.
  - Tenant resolution:
    - Query param: `?tenant=<tenant_id>` **or**
    - Header: `X-Tenant-ID: <tenant_id>`.
  - Request (JSON):
    ```json
    {
      "title": "Distributed Document Search – Design Doc",
      "content": "Full text extracted from the PDF goes here..."
    }
    ```
  - Response – `201 Created`:
    ```json
    {
      "id": 1,
      "tenant_id": "tenant-a",
      "title": "Distributed Document Search – Design Doc",
      "content": "Full text extracted from the PDF goes here...",
      "created_at": "2026-03-13T16:30:12.345678Z",
      "updated_at": "2026-03-13T16:30:12.345678Z"
    }
    ```

- **GET `/documents/{id}`**
  - Purpose: Fetch a specific document for a tenant.
  - Tenant context:
    - `?tenant=<tenant_id>` or `X-Tenant-ID: <tenant_id>`.
  - Response – `200 OK`:
    ```json
    {
      "id": 1,
      "tenant_id": "tenant-a",
      "title": "Distributed Document Search – Design Doc",
      "content": "Full text extracted from the PDF goes here...",
      "created_at": "...",
      "updated_at": "..."
    }
    ```
  - If tenant does not own the document: `404 Not Found` (tenant isolation).

- **DELETE `/documents/{id}`**
  - Purpose: Remove a document for a tenant.
  - Response – `204 No Content` on success.

- **GET `/documents/search?q={query}&tenant={tenantId}`**
  - Purpose: Full-text search over documents for a specific tenant.
  - Request example:
    - `GET /documents/search?q=kafka&tenant=tenant-a`
  - Response – `200 OK`:
    ```json
    [
      {
        "id": 3,
        "tenant_id": "tenant-a",
        "title": "Kafka for Event Streaming",
        "content": "Kafka is a distributed event streaming platform...",
        "created_at": "...",
        "updated_at": "..."
      },
      {
        "id": 1,
        "tenant_id": "tenant-a",
        "title": "Distributed Systems with Kafka",
        "content": "This document describes building distributed systems using Kafka...",
        "created_at": "...",
        "updated_at": "..."
      }
    ]
    ```
  - Behavior:
    - Enforces per-tenant rate limiting.
    - Returns top 100 results by FTS score and recency.

- **GET `/health`**
  - Purpose: Basic health probe with dependency status.
  - Response – `200 OK`:
    ```json
    {
      "status": "ok",
      "dependencies": {
        "database": "ok",
        "cache": "ok"
      }
    }
    ```

---

## 6. Consistency Model and Trade-offs

### 6.1 Current Prototype

- **Strong consistency**:
  - Reads and writes go to the same PostgreSQL database.
  - Search results reflect committed transactions immediately.
  - Simplified mental model for developers and operators.

### 6.2 Future with Elasticsearch

- **Eventual consistency between PostgreSQL and ES**:
  - Documents are written to PostgreSQL first, then propagated asynchronously to Elasticsearch via events.
  - There can be a small lag (seconds) where newly written documents are not yet visible in search results.

- **Trade-offs**:
  - **Pros**:
    - Decouples write path from search workload.
    - Enables horizontal scaling and richer search features.
  - **Cons**:
    - Additional complexity (indexer, reindexing, error handling).
    - Possible inconsistencies between SoR and search index that must be monitored and periodically reconciled.

---

## 7. Caching Strategy

### 7.1 Current Prototype

- **Layer**: In-process, in-memory cache using Django `LocMemCache`.
- **Usage**:
  - Per-tenant rate limiting: simple fixed-window counters (100 search req / 60s / tenant).

### 7.2 Future

- **Redis cluster**:
  - Centralized cache shared across multiple API/worker instances.
  - Use cases:
    - Caching hot search results for popular queries.
    - Storing rate-limiter counters (e.g., token bucket or sliding window).
    - Storing session and authentication tokens when needed.

- **HTTP edge caching (CDN / API gateway)**:
  - Cache search results where semantics allow.
  - Use cache keys including `tenant_id` and normalized query strings.

---

## 8. Message Queue Usage (Future)

- **Purpose**:
  - Decouple the synchronous write path from the asynchronous indexing path.
  - Smooth out traffic spikes and provide resilience to downstream ES outages.

- **Events**:
  - `DocumentCreated`, `DocumentUpdated`, `DocumentDeleted` with payload fields:
    - `document_id`, `tenant_id`, `title`, `content`, timestamps.

- **Behavior**:
  - API publishes events after successful DB commit.
  - Indexer consumes at its own pace, with retry logic and dead-letter handling.

---

## 9. Multi-Tenancy and Data Isolation

- **Tenant identification**:
  - Derived from:
    - Query param `?tenant=<tenant_id>` **or**
    - Header `X-Tenant-ID: <tenant_id>`.

- **Write path**:
  - The service never trusts client-provided `tenant_id` in the body.
  - It resolves tenant from context and injects it into the document model.

- **Read/search path**:
  - All queries are filtered by `tenant_id`.
  - A tenant can only access its own documents; others yield `404`.

- **Future ES strategy**:
  - Either:
    - Single shared index with `tenant_id` field and filtered aliases per tenant.
    - Or separate per-tenant indexes for strong logical isolation at the search layer.

---

## 10. Production Readiness Analysis

### 10.1 Scalability (100x growth)

- **Data volume scaling**:
  - Partition PostgreSQL tables by tenant or time (e.g., monthly partitions).
  - Use read replicas for reporting and non-critical reads.
  - Migrate full-text search from Postgres to Elasticsearch for better scalability.

- **Traffic scaling**:
  - Run multiple stateless API instances behind a load balancer.
  - Horizontal scale of Elasticsearch cluster (more nodes, shards).
  - Use Redis-based rate limiting and caching to lower backend load.

### 10.2 Resilience

- **Patterns**:
  - Circuit breakers around Elasticsearch and other external dependencies.
  - Retry with exponential backoff for transient ES/queue failures.
  - Fallback to reduced functionality (e.g., fallback to Postgres FTS or cached results).
  - Graceful degradation: return partial results or cached results when fresh search is unavailable.

- **Data durability**:
  - PostgreSQL with point-in-time recovery and automated backups.
  - Elasticsearch with appropriate replica configuration and snapshot backups.

### 10.3 Security

- **Authentication & Authorization**:
  - API gateway / identity provider (OIDC/OAuth2/JWT).
  - Per-tenant roles and permissions enforced in the API layer.

- **Data isolation**:
  - Strict filtering by `tenant_id` in all queries.
  - Optional per-tenant indexes or clusters in ES for stronger isolation.

- **Encryption**:
  - TLS for all external traffic.
  - Encryption at rest (PostgreSQL, Elasticsearch, and backups).

- **API security**:
  - Input validation and output encoding.
  - Rate limiting, WAF rules, and audit logging.

### 10.4 Observability

- **Metrics**:
  - Request rate, latency (P50/P95/P99), error rates by endpoint and tenant.
  - DB and ES query latencies, cache hit/miss ratios.

- **Logging**:
  - Structured, JSON logs with correlation IDs and tenant IDs.
  - Centralized log aggregation (e.g., ELK, Loki).

- **Tracing**:
  - Distributed tracing (OpenTelemetry) across:
    - API layer.
    - Message queue.
    - Indexer service.
    - Database and Elasticsearch.

### 10.5 Performance

- **DB optimization**:
  - Proper indexes on `tenant_id`, `created_at`, and FTS vectors.
  - Query tuning and connection pooling.

- **Search optimization**:
  - ES index design: analyzers, doc mapping, shard strategy.
  - Warmup of popular queries.
  - Efficient pagination and result window settings.

### 10.6 Operations

- **Deployment**:
  - Containerized services with CI/CD pipeline.
  - Rolling or blue-green deployments for zero-downtime upgrades.

- **Backups & Recovery**:
  - Automated PostgreSQL and ES snapshots.
  - Regular restore drills to validate RTO/RPO objectives.

- **SLA (99.95%+)**:
  - HA for all critical components (DB, ES, API).
  - Multi-AZ or multi-region deployment depending on business needs.
  - Clear runbooks for incidents and automated alerting.

---

## 11. Experience Showcase (Template Text – Customize as Needed)

> **Note:** The following are example narratives; replace with your own experience for the actual submission.

### 11.1 Similar Distributed System

In a previous role, I designed and implemented a multi-tenant analytics platform that ingested event streams from thousands of client applications. The system processed hundreds of millions of events per day using a Kafka-based ingestion pipeline, with a microservice architecture for enrichment and aggregation. We used Cassandra as the primary time-series store and Elasticsearch for ad-hoc search, enabling sub-second query performance for complex filters across large datasets.

### 11.2 Performance Optimization

On that platform, I led an optimization effort focused on our most expensive dashboard queries. By introducing better data partitioning, adding targeted secondary indexes, and caching common query results in Redis, we reduced P95 dashboard load times from ~3 seconds to under 400 ms, while also cutting database CPU utilization by more than 50%.

### 11.3 Production Incident

We once encountered a production incident where a sudden traffic spike combined with a misconfigured index template caused Elasticsearch cluster instability and elevated error rates. I coordinated the incident response: throttling non-critical workloads, temporarily disabling heavy analytics queries, and rebalancing index shards. After stabilizing the cluster, we implemented new safeguards including stricter index templates, pre-production load testing, and automated cluster health checks with alerts.

### 11.4 Architectural Trade-off

When designing a feature that required real-time updates and historical analytics, I chose a dual-storage approach: streaming recent events into Redis for millisecond-latency real-time views, while batching them into a columnar warehouse (e.g., BigQuery) for long-term reporting. This architecture balanced the need for instant feedback in the UI against cost-effective analytics at scale, while keeping the complexity manageable for the team.

---

## 12. AI Tool Usage

For this prototype and documentation, AI tools (such as GitHub Copilot and ChatGPT/Cursor) were used to:

- Bootstrap Django boilerplate (project/app scaffolding, serializers, viewsets).
- Draft and refine API contracts and example requests.
- Generate initial versions of this architecture and production-readiness document.
- Suggest Docker/Docker-compose configurations for local development.

All AI-generated content was reviewed and adapted to fit the specific requirements of the assignment, the chosen technology stack (Django + PostgreSQL + future Elasticsearch), and realistic production scenarios.

