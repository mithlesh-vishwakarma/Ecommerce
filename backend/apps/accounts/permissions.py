from rest_framework.permissions import BasePermission


class IsSuperAdmin(BasePermission):
    """
    Only Django superusers can manage staff roles.
    """

    message = (
        "Only the Super Admin can manage roles "
        "and staff permissions."
    )

    def has_permission(self, request, view):
        return (
            request.user
            and request.user.is_authenticated
            and request.user.is_superuser
        )


class HasModelPermission(BasePermission):
    """
    Check Django's model permissions based on
    the HTTP method.
    """

    message = "You do not have permission to perform this action."

    def _get_model(self, view):
        queryset = getattr(view, "queryset", None)
        if queryset is not None:
            return queryset.model
        if hasattr(view, "get_queryset"):
            return view.get_queryset().model
        return None

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated or not request.user.is_active:
            return False

        # Superuser gets everything
        if request.user.is_superuser:
            return True

        model = self._get_model(view)
        if model is None:
            return False

        if request.method in ["GET", "HEAD", "OPTIONS"]:
            action = "view"
        elif request.method == "POST":
            action = "add"
        elif request.method in ["PUT", "PATCH"]:
            action = "change"
        elif request.method == "DELETE":
            action = "delete"
        else:
            return False

        permission_name = (
            f"{model._meta.app_label}."
            f"{action}_"
            f"{model._meta.model_name}"
        )

        return request.user.has_perm(permission_name)


class IsOwner(BasePermission):
    """
    Object-level permission ensuring customers can only access their own resources.
    """

    message = "You do not have permission to access this resource."

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False

        if hasattr(obj, "user"):
            return obj.user_id == request.user.id
        if hasattr(obj, "cart"):
            return obj.cart.user_id == request.user.id
        if hasattr(obj, "wishlist"):
            return obj.wishlist.user_id == request.user.id
        if hasattr(obj, "order"):
            return obj.order.user_id == request.user.id
        if hasattr(obj, "payment"):
            return obj.payment.order.user_id == request.user.id

        return False


class IsOrderOwnerOrViewer(BasePermission):
    """
    Allows access to an order if the user owns it, is a superuser,
    or has the 'orders.view_order' permission.
    """

    message = "You do not have permission to access this order."

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False

        return (
            obj.user_id == request.user.id
            or request.user.is_superuser
            or request.user.has_perm("orders.view_order")
        )


class CanInitiateRefund(BasePermission):
    """
    Allows refund initiation only for Super Admins or users
    explicitly granted the 'payments.add_refund' permission.
    """

    message = "You do not have permission to initiate refunds."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and (
                request.user.is_superuser
                or request.user.has_perm("payments.add_refund")
            )
        )


class CanManageOrders(BasePermission):
    """
    Allows order status management only for Super Admins or staff
    explicitly granted the 'orders.change_order' permission.
    """

    message = "You do not have permission to update order status."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and (
                request.user.is_superuser
                or request.user.has_perm("orders.change_order")
            )
        )


class CanModerateReviews(BasePermission):
    """
    Allows review moderation only for Super Admins or authorized staff
    explicitly granted 'reviews.change_review' (e.g. Customer Support).
    """

    message = "You do not have permission to moderate reviews."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and (
                request.user.is_superuser
                or request.user.has_perm("reviews.change_review")
            )
        )