from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from .views import CabinetView, SectionView, VirtualMachineCreateView, VirtualMachineView

app_name = "cabinet"

urlpatterns = [
    path("", CabinetView.as_view(), name="home"),
    path("login/", LoginView.as_view(template_name="cabinet/login.html"), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("virtual-machines/create/", VirtualMachineCreateView.as_view(), name="virtual-machine-create"),
    path("virtual-machines/<int:pk>/", VirtualMachineView.as_view(), name="virtual-machine"),
    path("<slug:section>/", SectionView.as_view(), name="section"),
]
