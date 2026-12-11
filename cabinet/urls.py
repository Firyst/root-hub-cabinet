from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from .views import CabinetView, SectionView

app_name = "cabinet"

urlpatterns = [
    path("", CabinetView.as_view(), name="home"),
    path("login/", LoginView.as_view(template_name="cabinet/login.html"), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("<slug:section>/", SectionView.as_view(), name="section"),
]
