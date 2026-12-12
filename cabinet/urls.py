from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from .views import (
    CabinetView, NodeHistoryView, NodeMetricsView, NodeStatusView, SectionView, VirtualMachineChangeView, VirtualMachineConsoleView, VirtualMachineCreateView,
    VirtualMachineDeleteView, VirtualMachineLiveView, VirtualMachinePowerStatusView, VirtualMachinePowerView,
    VirtualMachineStatisticsView, VirtualMachineView,
)

app_name = "cabinet"

urlpatterns = [
    path("", CabinetView.as_view(), name="home"),
    path("login/", LoginView.as_view(template_name="cabinet/login.html"), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("node-status/", NodeStatusView.as_view(), name="node-status"),
    path("node-status/live/", NodeMetricsView.as_view(), name="node-metrics"),
    path("node-status/history/", NodeHistoryView.as_view(), name="node-history"),
    path("virtual-machines/create/", VirtualMachineCreateView.as_view(), name="virtual-machine-create"),
    path("virtual-machines/live/", VirtualMachineLiveView.as_view(), name="virtual-machines-live"),
    path("virtual-machines/<int:pk>/live/", VirtualMachineLiveView.as_view(), name="virtual-machine-live"),
    path(
        "virtual-machines/<int:pk>/console/",
        VirtualMachineConsoleView.as_view(),
        name="virtual-machine-console",
    ),
    path(
        "virtual-machines/<int:pk>/statistics/",
        VirtualMachineStatisticsView.as_view(),
        name="virtual-machine-statistics",
    ),
    path("virtual-machines/<int:pk>/change/", VirtualMachineChangeView.as_view(), name="virtual-machine-change"),
    path("virtual-machines/<int:pk>/delete/", VirtualMachineDeleteView.as_view(), name="virtual-machine-delete"),
    path("virtual-machines/<int:pk>/power/", VirtualMachinePowerView.as_view(), name="virtual-machine-power"),
    path(
        "virtual-machines/<int:pk>/power/status/",
        VirtualMachinePowerStatusView.as_view(),
        name="virtual-machine-power-status",
    ),
    path("virtual-machines/<int:pk>/", VirtualMachineView.as_view(), name="virtual-machine"),
    path("<slug:section>/", SectionView.as_view(), name="section"),
]
