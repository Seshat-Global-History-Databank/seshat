import csv
import re
from datetime import datetime
from decimal import Decimal
from io import StringIO

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Prefetch, Q, prefetch_related_objects
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from .models import CoinHoard, CoinHoardPolityMapping, Polity

CHRE_BASE_URL = "https://chre.ashmus.ox.ac.uk/hoard/"
BNS_RECORD_BASE_URL = "https://www.britnumsoc.uk/hoard/"
COINHOARDS_ORG_RECORD_BASE_URL = "http://coinhoards.org/id/"
CHRE_DATA_SOURCE = "Coin Hoards of the Roman Empire"
BNS_DATA_SOURCE = "British Numismatic Society"
COINHOARDS_ORG_DATA_SOURCE = "CoinHoards.org"
RATING_MAP = {
    "1": ("poor", "rating-poor"),
    "2": ("fair", "rating-fair"),
    "3": ("good", "rating-good"),
    "4": ("excellent", "rating-excellent"),
}


def _rating_meta(value):
    return RATING_MAP.get(str(value or "").strip(), ("-", "rating-empty"))


def _is_direct_external_record_url(data_source, external_url):
    source = str(data_source or "").strip()
    url = str(external_url or "").strip()
    if source == BNS_DATA_SOURCE:
        return "britnumsoc.uk/hoard/" in url
    if source == COINHOARDS_ORG_DATA_SOURCE:
        return "coinhoards.org/id/" in url
    return False


def _source_record_url_from_parts(
    data_source,
    raw_external_id,
    external_dataset_id,
    external_url,
):
    ext = str(external_dataset_id or "").strip().upper()
    if ext.startswith("CHRE") and ext[4:].isdigit():
        return f"{CHRE_BASE_URL}{int(ext[4:])}"

    source = str(data_source or "").strip()
    if _is_direct_external_record_url(source, external_url):
        return str(external_url or "").strip()

    raw_id = str(raw_external_id or "").strip()
    if source == CHRE_DATA_SOURCE and raw_id.isdigit():
        return f"{CHRE_BASE_URL}{int(raw_id)}"
    if source == BNS_DATA_SOURCE and raw_id:
        return f"{BNS_RECORD_BASE_URL}{raw_id}"
    if source == COINHOARDS_ORG_DATA_SOURCE and raw_id:
        return f"{COINHOARDS_ORG_RECORD_BASE_URL}{raw_id}"
    return ""


def _source_record_url(hoard):
    return _source_record_url_from_parts(
        hoard.data_source,
        hoard.raw_external_id,
        hoard.external_dataset_id,
        hoard.external_url,
    )


COINHOARD_CSV_COLUMN_GROUPS = (
    (
        "Identification",
        (
            ("external_dataset_id", "External dataset ID"),
            ("seshat_id", "Seshat ID"),
            ("raw_external_id", "Raw external ID"),
            ("hoard_name", "Hoard name"),
            ("number_of_coins", "Number of coins"),
            ("data_source", "Data source"),
        ),
    ),
    (
        "Location",
        (
            ("mapped_polities", "Mapped polities (new_name)"),
            ("city", "City"),
            ("county", "County"),
            ("region", "Region"),
            ("country", "Country"),
            ("latitude", "Latitude"),
            ("longitude", "Longitude"),
            ("altitude", "Altitude"),
        ),
    ),
    (
        "Years",
        (
            ("year_from", "Terminal year (from)"),
            ("year_to", "Terminal year (to)"),
            ("deposit_year_from", "Deposit year (from)"),
            ("deposit_year_to", "Deposit year (to)"),
            ("deposit_display", "Deposit date display"),
            ("opening_year1", "Opening year (from)"),
            ("opening_year2", "Opening year (to)"),
            ("discovery_year1", "Discovery year (from)"),
            ("discovery_year2", "Discovery year (to)"),
        ),
    ),
    (
        "Discovery context",
        (("discovery_method", "Discovery method"),),
    ),
    (
        "Ratings",
        (
            ("find_spot_rating", "Find spot rating"),
            ("contextual_rating", "Contextual rating"),
            ("numismatic_rating", "Numismatic rating"),
        ),
    ),
    (
        "Narrative & links",
        (
            ("summary", "Summary"),
            ("external_source_text", "External source text"),
            ("external_url", "External URL"),
            ("source_record_url", "Source record URL"),
        ),
    ),
    (
        "Record metadata",
        (
            ("created_at", "Created at"),
            ("updated_at", "Updated at"),
        ),
    ),
)

COINHOARD_CSV_COLUMNS = tuple(col for _title, cols in COINHOARD_CSV_COLUMN_GROUPS for col in cols)

COINHOARD_CSV_ALLOWED = frozenset(k for k, _ in COINHOARD_CSV_COLUMNS)
COINHOARD_CSV_LABEL_BY_KEY = dict(COINHOARD_CSV_COLUMNS)

COINHOARD_CSV_DELIMITERS = {
    "comma": ",",
    "semicolon": ";",
    "tab": "\t",
    "pipe": "|",
}

def _coinhoard_mapped_polity_label(polity):
    base = (polity.long_name or polity.name or "").strip() or "-"
    nn = (polity.new_name or "").strip()
    return f"{base} ({nn})" if nn else base


def _coinhoard_mapped_polity_choices():
    polities = (
        Polity.objects.filter(coinhoard_mappings__isnull=False)
        .distinct()
        .order_by("long_name", "name")
        .only("id", "long_name", "name", "new_name")
    )
    return [{"id": p.id, "label": _coinhoard_mapped_polity_label(p)} for p in polities]


def _coinhoard_dataset_choices():
    return list(
        CoinHoard.objects.exclude(data_source="")
        .exclude(data_source__isnull=True)
        .values("data_source")
        .annotate(count=Count("id"))
        .order_by("data_source")
    )


def _valid_selected_polity_ids(request):
    raw_ids = request.GET.getlist("polity")
    unique_ids = []
    seen = set()
    for raw in raw_ids:
        value = (raw or "").strip()
        if not value.isdigit() or value in seen:
            continue
        seen.add(value)
        unique_ids.append(value)
    return unique_ids


COINHOARD_CSV_DEFAULT_COLS = (
    "external_dataset_id",
    "hoard_name",
    "mapped_polities",
    "number_of_coins",
    "year_from",
    "year_to",
    "deposit_year_from",
    "deposit_year_to",
    "latitude",
    "longitude",
    "region",
    "country",
    "source_record_url",
    "external_url",
)

POLITY_COINHOARD_PREVIEW_LIMIT = 10


def _format_year(value):
    if value is None:
        return ""
    return f"{abs(value)} BCE" if value < 0 else f"{value} CE"


def _format_year_range(start, end):
    if start is None and end is None:
        return ""
    if start is None:
        return _format_year(end)
    if end is None or start == end:
        return _format_year(start)
    return f"{_format_year(start)} to {_format_year(end)}"


def _format_deposit_date(hoard):
    start, end = hoard.deposit_year_from, hoard.deposit_year_to
    range_text = _format_year_range(start, end)
    display = (hoard.deposit_display or "").strip()
    if start is None and end is None:
        return display

    # Reviewed imports retain a source expression after a normalized date label.
    reviewed = re.fullmatch(
        r"(Reported|Range|Estimated|From/after|Before/by) "
        r"-?\d+(?:--?\d+)? \(source: (.*)\)",
        display,
        flags=re.DOTALL,
    )
    if reviewed:
        kind, source = reviewed.groups()
        if kind == "Estimated":
            if start is None:
                return f"By approximately {_format_year(end)}"
            if end is None:
                return f"From approximately {_format_year(start)}"
            return f"Approximately {range_text}"
        if kind == "From/after" and end is None:
            prefix = "After" if re.search(r"\b(after|nach)\b", source, re.I) else "From"
            return f"{prefix} {_format_year(start)}"
        if kind == "Before/by" and start is None:
            prefix = "Before" if re.search(r"\b(before|vor)\b", source, re.I) else "By"
            return f"{prefix} {_format_year(end)}"
    elif display:
        qualifier = re.match(
            r"(?:(?:not\s+)?(?:after|before)|from|by|about|around|approximately|"
            r"estimated|circa|ca?\.?|um|nach|vor|ab|bis|post|ante|"
            r"early|middle|mid|late|Anfang|Mitte|Ende)\s*-?\d",
            display,
            re.I,
        )
        dated = re.match(r"-?\d", display)
        if qualifier or (dated and ("?" in display or re.search(r"\bca?\.\s*\d", display, re.I))):
            return display

    if start is None:
        return f"By {_format_year(end)}"
    if end is None:
        return f"From {_format_year(start)}"
    return range_text


def _coinhoard_location_label(hoard):
    parts = []
    seen = set()
    for value in (hoard.city, hoard.county, hoard.region, hoard.country):
        part = str(value or "").strip()
        normalized = part.casefold()
        if part and normalized not in seen:
            seen.add(normalized)
            parts.append(part)
    if parts:
        return ", ".join(parts)
    if hoard.latitude is not None and hoard.longitude is not None:
        return f"{hoard.latitude:.3f}, {hoard.longitude:.3f}"
    return ""


def coinhoard_polity_context(polity_id, preview_limit=POLITY_COINHOARD_PREVIEW_LIMIT):
    queryset = CoinHoard.objects.filter(
        polity_mappings__polity_id=polity_id
    ).distinct()
    count = queryset.count()
    context = {
        "associated_coinhoards": [],
        "coinhoard_count": count,
        "coinhoard_dataset_counts": [],
        "coinhoard_has_more": False,
    }
    if not count:
        return context

    context["coinhoard_dataset_counts"] = list(
        CoinHoard.objects.filter(polity_mappings__polity_id=polity_id)
        .order_by()
        .values("data_source")
        .annotate(count=Count("id", distinct=True))
        .order_by("data_source")
    )
    hoards = list(queryset.order_by("external_dataset_id")[:preview_limit])
    for hoard in hoards:
        hoard.location_label = _coinhoard_location_label(hoard)
        hoard.terminal_year_label = _format_year_range(hoard.year_from, hoard.year_to)
        hoard.deposit_year_label = _format_deposit_date(hoard)

    context["associated_coinhoards"] = hoards
    context["coinhoard_has_more"] = count > len(hoards)
    return context


def _has_terminal_date_q():
    return Q(year_from__isnull=False) | Q(year_to__isnull=False)


def _has_deposit_date_q():
    return Q(deposit_year_from__isnull=False) | Q(deposit_year_to__isnull=False)


def _range_end_gte_q(start_field, end_field, value):
    return Q(**{f"{end_field}__gte": value}) | (
        Q(**{f"{end_field}__isnull": True}) & Q(**{f"{start_field}__gte": value})
    )


def _range_start_lte_q(start_field, end_field, value):
    return Q(**{f"{start_field}__lte": value}) | (
        Q(**{f"{start_field}__isnull": True}) & Q(**{f"{end_field}__lte": value})
    )


def _temporal_filter_q(predicate):
    has_terminal = _has_terminal_date_q()
    deposit_fallback = ~has_terminal & _has_deposit_date_q()
    return (
        has_terminal & predicate("year_from", "year_to")
    ) | (
        deposit_fallback & predicate("deposit_year_from", "deposit_year_to")
    )


def _filtered_coinhoard_queryset(request):
    q = request.GET.get("q", "").strip()
    dataset = request.GET.get("dataset", "").strip()
    start = request.GET.get("start_year", "").strip()
    end = request.GET.get("end_year", "").strip()

    queryset = CoinHoard.objects.all()

    if q:
        queryset = queryset.filter(
            Q(external_dataset_id__icontains=q)
            | Q(hoard_name__icontains=q)
            | Q(country__icontains=q)
        )

    if dataset:
        queryset = queryset.filter(data_source=dataset)

    try:
        if start:
            start_int = int(start)
            queryset = queryset.filter(
                _temporal_filter_q(
                    lambda start_field, end_field: _range_end_gte_q(
                        start_field, end_field, start_int
                    )
                )
            )
        if end:
            end_int = int(end)
            queryset = queryset.filter(
                _temporal_filter_q(
                    lambda start_field, end_field: _range_start_lte_q(
                        start_field, end_field, end_int
                    )
                )
            )
    except ValueError:
        pass

    selected_polity_ids = _valid_selected_polity_ids(request)
    if selected_polity_ids:
        queryset = queryset.filter(polity_mappings__polity_id__in=selected_polity_ids).distinct()

    return queryset, q, dataset, start, end, selected_polity_ids


def _mapped_polities_export_text(hoard):
    seen = set()
    parts = []
    for mapping in hoard.polity_mappings.all():
        polity = mapping.polity
        if polity.id in seen:
            continue
        seen.add(polity.id)
        new_name = (polity.new_name or "").strip()
        if new_name:
            parts.append(new_name)
    return " & ".join(parts)


def _coinhoard_csv_cell_value(hoard, key):
    if key == "source_record_url":
        return _source_record_url(hoard)
    if key == "mapped_polities":
        return _mapped_polities_export_text(hoard)
    value = getattr(hoard, key)
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f").rstrip("0").rstrip(".") or "0"
    return str(value)


@login_required
def hoard_list(request):
    queryset, q, dataset, start, end, selected_polity_ids = _filtered_coinhoard_queryset(
        request
    )
    dataset_options = _coinhoard_dataset_choices()
    polity_options = _coinhoard_mapped_polity_choices()
    polity_label_by_id = {str(item["id"]): item["label"] for item in polity_options}
    selected_polity_items = [
        {"id": pid, "label": polity_label_by_id[pid]}
        for pid in selected_polity_ids
        if pid in polity_label_by_id
    ]
    selected_polity_labels = [item["label"] for item in selected_polity_items]

    paginator = Paginator(queryset, 50)
    page_obj = paginator.get_page(request.GET.get("page", 1))
    prefetch_related_objects(
        page_obj.object_list,
        Prefetch(
            "polity_mappings",
            queryset=CoinHoardPolityMapping.objects.select_related("polity").order_by(
                "polity__long_name", "polity__name"
            ),
        ),
    )

    for hoard in page_obj.object_list:
        hoard.findspot_label, hoard.findspot_class = _rating_meta(hoard.find_spot_rating)
        hoard.context_label, hoard.context_class = _rating_meta(hoard.contextual_rating)
        hoard.numismatic_label, hoard.numismatic_class = _rating_meta(hoard.numismatic_rating)
        hoard.source_record_url = _source_record_url(hoard)
        hoard.terminal_year_label = _format_year_range(hoard.year_from, hoard.year_to)
        hoard.deposit_year_label = _format_deposit_date(hoard)
        seen_polity_ids = set()
        hoard.mapped_polities = []
        for mapping in hoard.polity_mappings.all():
            polity = mapping.polity
            if polity.id in seen_polity_ids:
                continue
            seen_polity_ids.add(polity.id)
            display = (polity.long_name or polity.name or "").strip() or "-"
            new_name = (polity.new_name or "").strip()
            hoard.mapped_polities.append(
                {"display": display, "new_name": new_name, "polity_id": polity.id}
            )

    return render(
        request,
        "core/coinhoards/hoard_list.html",
        {
            "page_obj": page_obj,
            "q": q,
            "selected_dataset": dataset,
            "coinhoard_dataset_options": dataset_options,
            "start_year": start,
            "end_year": end,
            "selected_polity_ids": selected_polity_ids,
            "selected_polity_items": selected_polity_items,
            "selected_polity_labels": selected_polity_labels,
            "coinhoard_polity_options": polity_options,
            "coinhoard_csv_column_groups": COINHOARD_CSV_COLUMN_GROUPS,
            "coinhoard_csv_default_cols": COINHOARD_CSV_DEFAULT_COLS,
        },
    )


@login_required
def hoard_export_csv(request):
    selected = {c for c in request.GET.getlist("col") if c in COINHOARD_CSV_ALLOWED}
    if not selected:
        return HttpResponseBadRequest("Select at least one column.")

    ordered_keys = [k for k, _ in COINHOARD_CSV_COLUMNS if k in selected]
    labels = [COINHOARD_CSV_LABEL_BY_KEY[k] for k in ordered_keys]

    delim_key = request.GET.get("delimiter", "pipe").strip().lower()
    delimiter = COINHOARD_CSV_DELIMITERS.get(delim_key)
    if delimiter is None:
        return HttpResponseBadRequest("Invalid delimiter.")

    queryset, *_ = _filtered_coinhoard_queryset(request)
    if "mapped_polities" in ordered_keys:
        queryset = queryset.prefetch_related(
            Prefetch(
                "polity_mappings",
                queryset=CoinHoardPolityMapping.objects.select_related("polity").order_by(
                    "polity__long_name", "polity__name"
                ),
            )
        )

    buf = StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=delimiter, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(labels)

    for hoard in queryset.order_by("external_dataset_id"):
        writer.writerow([_coinhoard_csv_cell_value(hoard, k) for k in ordered_keys])

    ts = timezone.now().strftime("%Y%m%d_%H%M%S")
    filename = f"coinhoards_export_{ts}.csv"
    response = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def hoard_detail(request, external_dataset_id):
    hoard = get_object_or_404(
        CoinHoard.objects.prefetch_related(
            Prefetch(
                "polity_mappings",
                queryset=CoinHoardPolityMapping.objects.select_related("polity", "cliopatria_shape").order_by(
                    "polity__long_name", "polity__name", "id"
                ),
            )
        ),
        external_dataset_id=external_dataset_id,
    )
    hoard.source_record_url = _source_record_url(hoard)
    hoard.findspot_label, hoard.findspot_class = _rating_meta(hoard.find_spot_rating)
    hoard.context_label, hoard.context_class = _rating_meta(hoard.contextual_rating)
    hoard.numismatic_label, hoard.numismatic_class = _rating_meta(hoard.numismatic_rating)
    hoard.deposit_year_label = _format_deposit_date(hoard)
    hoard.polity_mapping_rows = []
    for mapping in hoard.polity_mappings.all():
        polity_name = (mapping.polity.long_name or mapping.polity.name or "").strip() or "-"
        shape_name = ""
        if mapping.cliopatria_shape_id and mapping.cliopatria_shape:
            shape_name = (mapping.cliopatria_shape.name or "").strip()
        hoard.polity_mapping_rows.append(
            {
                "polity_name": polity_name,
                "polity_new_name": (mapping.polity.new_name or "").strip(),
                "polity_id": mapping.polity_id,
                "polity_year_from": mapping.polity.start_year,
                "polity_year_to": mapping.polity.end_year,
                "overlap_year_from": mapping.overlap_year_from,
                "overlap_year_to": mapping.overlap_year_to,
                "temporal_match_basis": mapping.temporal_match_basis,
                "shape_name": shape_name,
            }
        )
    return render(request, "core/coinhoards/hoard_detail.html", {"hoard": hoard})


@login_required
def hoard_list_json(request):
    rows = list(
        CoinHoard.objects.values(
            "external_dataset_id",
            "raw_external_id",
            "data_source",
            "hoard_name",
            "number_of_coins",
            "opening_year1",
            "opening_year2",
            "year_from",
            "year_to",
            "deposit_year_from",
            "deposit_year_to",
            "deposit_display",
            "latitude",
            "longitude",
            "region",
            "country",
            "external_source_text",
            "external_url",
        )[:500]
    )
    for row in rows:
        row["source_record_url"] = _source_record_url_from_parts(
            row.get("data_source"),
            row.get("raw_external_id"),
            row.get("external_dataset_id"),
            row.get("external_url"),
        )
    return JsonResponse({"count": len(rows), "results": rows})
