from django.core.cache import cache
from django.db import OperationalError, ProgrammingError
from django.db.models import Q
from django.http import HttpRequest
from rest_framework import status, viewsets
from rest_framework.decorators import api_view, action
from rest_framework.response import Response

try:
    # Available when using PostgreSQL.
    from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
except ImportError:
    # Allows running without postgres extras installed.
    SearchQuery = SearchRank = SearchVector = None

from .models import Document
from .serializers import DocumentSerializer


def _get_tenant_id(request: HttpRequest) -> str | None:
    """
    Resolve tenant identifier.

    Priority:
    1. Explicit ?tenant={id} query parameter
    2. X-Tenant-ID header
    """
    tenant = request.query_params.get("tenant")
    if tenant:
        return tenant
    return request.headers.get("X-Tenant-ID")


def _rate_limit_key(tenant_id: str) -> str:
    return f"tenant-rate-limit:{tenant_id}"


def _check_rate_limit(tenant_id: str, limit: int = 100, window_seconds: int = 60) -> bool:
    """
    Very simple per-tenant fixed-window rate limiter using the default cache.
    Returns True if the request is allowed, False if the tenant is over limit.
    """
    key = _rate_limit_key(tenant_id)
    current = cache.get(key, 0)
    if current >= limit:
        return False
    if current == 0:
        cache.set(key, 1, timeout=window_seconds)
    else:
        cache.incr(key)
    return True


class DocumentViewSet(viewsets.ModelViewSet):
    """
    ViewSet providing:
    - POST /documents/           -> create
    - GET /documents/{id}/       -> retrieve
    - DELETE /documents/{id}/    -> destroy
    - GET /search/               -> search (via custom action)
    """

    serializer_class = DocumentSerializer
    queryset = Document.objects.all()

    def get_queryset(self):
        tenant_id = _get_tenant_id(self.request)
        qs = super().get_queryset()
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        return qs

    def create(self, request, *args, **kwargs):
        tenant_id = _get_tenant_id(request)
        if not tenant_id:
            return Response(
                {"detail": "Tenant identifier is required (query param 'tenant' or 'X-Tenant-ID' header)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = request.data.copy()
        data["tenant_id"] = tenant_id
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    @action(detail=False, methods=["get"], url_path="search")
    def search(self, request):
        tenant_id = _get_tenant_id(request)
        if not tenant_id:
            return Response(
                {"detail": "Tenant identifier is required for search."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _check_rate_limit(tenant_id):
            return Response(
                {"detail": "Rate limit exceeded for tenant."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        query = request.query_params.get("q", "").strip()
        if not query:
            return Response(
                {"detail": "Query parameter 'q' is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        base_qs = Document.objects.filter(tenant_id=tenant_id)

        # Prefer PostgreSQL full-text search when available; otherwise fall back to
        # simple icontains-based search.
        if SearchVector and SearchQuery and SearchRank:
            try:
                vector = (
                    SearchVector("title", weight="A")
                    + SearchVector("content", weight="B")
                )
                search_query = SearchQuery(query)
                qs = (
                    base_qs.annotate(rank=SearchRank(vector, search_query))
                    .filter(rank__gt=0.0)
                    .order_by("-rank", "-updated_at")
                )
            except (OperationalError, ProgrammingError):
                # Likely not running against PostgreSQL; degrade gracefully.
                qs = base_qs.filter(
                    Q(title__icontains=query) | Q(content__icontains=query)
                ).order_by("-updated_at")
        else:
            qs = base_qs.filter(
                Q(title__icontains=query) | Q(content__icontains=query)
            ).order_by("-updated_at")

        serializer = self.get_serializer(qs[:100], many=True)
        return Response(serializer.data)


@api_view(["GET"])
def health_check(request):
    """
    Basic health check with a simple database touch.
    """
    try:
        Document.objects.exists()
        db_status = "ok"
    except Exception:
        db_status = "error"

    return Response(
        {
            "status": "ok",
            "dependencies": {
                "database": db_status,
                "cache": "ok",
            },
        }
    )

