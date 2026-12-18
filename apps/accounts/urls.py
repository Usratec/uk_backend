from django.urls import path

from apps.accounts import apple_views, cabinet_views, deletion_views, views

urlpatterns = [
    path("auth/apple/nonce/", apple_views.AppleNonceView.as_view(), name="auth-apple-nonce"),
    path("auth/apple/", apple_views.AppleSignInView.as_view(), name="auth-apple"),
    path("auth/apple/link/", apple_views.AppleLinkView.as_view(), name="auth-apple-link"),
    path("auth/register/", views.RegisterView.as_view(), name="auth-register"),
    path("auth/login/", views.LoginView.as_view(), name="auth-login"),
    path("auth/google/", views.GoogleSignInView.as_view(), name="auth-google"),
    path("auth/google/link/", views.GoogleLinkView.as_view(), name="auth-google-link"),
    path("auth/logout/", views.LogoutView.as_view(), name="auth-logout"),
    path("auth/token/refresh/", views.TokenRefreshView.as_view(), name="auth-token-refresh"),
    path("auth/email/verify/", views.EmailVerifyView.as_view(), name="auth-email-verify"),
    path("auth/email/verify/resend/", views.EmailVerifyResendView.as_view(), name="auth-email-verify-resend"),
    path("auth/password/reset/", views.PasswordResetRequestView.as_view(), name="auth-password-reset"),
    path(
        "auth/password/reset/confirm/",
        views.PasswordResetConfirmView.as_view(),
        name="auth-password-reset-confirm",
    ),
    # The customer's own account area.
    path("cabinet/profile/", cabinet_views.ProfileView.as_view(), name="cabinet-profile"),
    path("cabinet/account/", deletion_views.AccountDeletionView.as_view(), name="cabinet-account-delete"),
    path("cabinet/profile/photo/", cabinet_views.ProfilePhotoView.as_view(), name="cabinet-profile-photo"),
    path("cabinet/email/change/", cabinet_views.EmailChangeRequestView.as_view(), name="cabinet-email-change"),
    path(
        "cabinet/email/change/confirm/",
        cabinet_views.EmailChangeConfirmView.as_view(),
        name="cabinet-email-change-confirm",
    ),
    path("cabinet/password/change/", cabinet_views.PasswordChangeView.as_view(), name="cabinet-password-change"),
    path("cabinet/account/delete/", cabinet_views.AccountDeleteView.as_view(), name="cabinet-account-delete"),
    path("cabinet/subscription/", cabinet_views.SubscriptionStatusView.as_view(), name="cabinet-subscription"),
]
