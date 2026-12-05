from rest_framework.pagination import PageNumberPagination


class StandardResultsSetPagination(PageNumberPagination):
    """
    Standard pagination preserving {count, next, previous, results}
    while allowing configurable page_size up to max_page_size.
    """
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100
