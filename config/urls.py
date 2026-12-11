from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView

urlpatterns = [
    path("", TemplateView.as_view(template_name="landing/index.html"), name="landing"),
    path("admin/", admin.site.urls),
    path("cabinet/", include("cabinet.urls")),
]
