from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from .inference_views import InferenceCancelView, InferenceLiveView, InferenceQueueView, InferenceResultView
from .chat_views import ChatAutoStartView, ChatKeyView, ChatLiveView, ChatStartView
from .management_views import (
    AcceptInvitationView, GpuPowerView, InviteCreateView, ManageAccountView, ManagementIndexView,
)
from .model_keys import keys_api
from .model_service import usage_api, wake_api
from .task_views import (
    TaskCancelView, TaskCreateView, TaskDetailLiveView, TaskDetailView, TaskEnvironmentsView, TaskResultView,
    TasksLiveView, TasksView,
)
from .task_volume_views import TaskVolumeAccessView, TaskVolumeClearView, TaskVolumesView, VolumeUsageView
from . import routes
from .sandboxes import AccountSettings, SandboxCreate, SaveSandbox
from .volume_browser import VolumeBrowser
from . import storage_health
from .compute_api import heartbeat
from .task_worker_api import mock_worker_poll
from .views import (
    CabinetView, NodeHistoryView, NodeMetricsView, NodeStatusView, SectionView, VirtualMachineChangeView, VirtualMachineConsoleView, VirtualMachineCreateView,
    VirtualMachineDeleteView, VirtualMachineLiveView, VirtualMachinePowerStatusView, VirtualMachinePowerView,
    VirtualMachineStatisticsView, VirtualMachineView,
)

app_name = "cabinet"

urlpatterns = [
    path("host/v1/storage/", storage_health.submit, name="host-storage"),
    path("node-status/storage/", storage_health.panel, name="node-storage"),
    path("host/v1/routes/", routes.sync, name="host-routes"),
    path("host/v1/model/wake/", wake_api, name="model-wake"),
    path("host/v1/model/usage/", usage_api, name="model-usage"),
    path("host/v1/model/keys/", keys_api, name="model-keys"),
    path("chat/start/", ChatStartView.as_view(), name="chat-start"),
    path("chat/auto-start/", ChatAutoStartView.as_view(), name="chat-auto-start"),
    path("chat/key/", ChatKeyView.as_view(), name="chat-key"),
    path("chat/live/", ChatLiveView.as_view(), name="chat-live"),
    path("virtual-machines/<int:pk>/domain/", routes.configure, name="vm-domain"),
    path("", CabinetView.as_view(), name="home"),
    path("login/", LoginView.as_view(template_name="cabinet/login.html"), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("invite/", AcceptInvitationView.as_view(), name="invitation-accept"),
    path("management/", ManagementIndexView.as_view(), name="management"),
    path("management/gpu-power/", GpuPowerView.as_view(), name="gpu-power"),
    path("management/volumes/", VolumeUsageView.as_view(), name="volume-usage"),
    path("management/invite/", InviteCreateView.as_view(), name="invite-create"),
    path("management/accounts/<int:pk>/", ManageAccountView.as_view(), name="manage-account"),
    path("tasks/", TasksView.as_view(), name="tasks"),
    path("tasks/worker/v1/<slug:name>/heartbeat/", heartbeat, name="compute-heartbeat"),
    path("tasks/worker/poll/", mock_worker_poll, name="task-worker-poll"),
    path("tasks/live/", TasksLiveView.as_view(), name="tasks-live"),
    path("settings/", AccountSettings.as_view(), name="settings"),
    path("tasks/sandbox/", SandboxCreate.as_view(), name="sandbox-create"),
    path("tasks/create/", TaskCreateView.as_view(), name="task-create"),
    path("tasks/volumes/", TaskVolumesView.as_view(), name="task-volumes"),
    path("tasks/volumes/<uuid:pk>/files/", VolumeBrowser.as_view(), name="volume-files"),
    path("tasks/volumes/<uuid:pk>/access/", TaskVolumeAccessView.as_view(), name="task-volume-access"),
    path("tasks/volumes/<uuid:pk>/clear/", TaskVolumeClearView.as_view(), name="task-volume-clear"),
    path("tasks/environments/", TaskEnvironmentsView.as_view(), name="task-environments"),
    path("tasks/<uuid:pk>/save/", SaveSandbox.as_view(), name="sandbox-save"),
    path("tasks/<uuid:pk>/", TaskDetailView.as_view(), name="task-detail"),
    path("tasks/<uuid:pk>/live/", TaskDetailLiveView.as_view(), name="task-detail-live"),
    path("tasks/<uuid:pk>/cancel/", TaskCancelView.as_view(), name="task-cancel"),
    path("tasks/<uuid:pk>/result/", TaskResultView.as_view(), name="task-result"),
    path("inference/", InferenceQueueView.as_view(), name="inference-queue"),
    path("inference/live/", InferenceLiveView.as_view(), name="inference-live"),
    path("inference/<uuid:pk>/cancel/", InferenceCancelView.as_view(), name="inference-cancel"),
    path("inference/<uuid:pk>/result/", InferenceResultView.as_view(), name="inference-result"),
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
