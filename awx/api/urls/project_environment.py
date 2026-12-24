from django.urls import re_path

from awx.api.views import (
    ProjectEnvironmentList,
    ProjectEnvironmentDetail,
    ProjectEnvironmentActivityStreamList,
    ProjectEnvironmentCredentialsList,
    ProjectEnvironmentDeploymentsList,
    ProjectEnvironmentPlaybooks,
    ProjectEnvironmentVersionApprove,
    ProjectEnvironmentVersionCancel,
    ProjectEnvironmentVersionDeny,
    ProjectEnvironmentVersionDetail,
    ProjectEnvironmentVersionList,
    ProjectEnvironmentVersionsList,
)

urls = [
    re_path(r'^$', ProjectEnvironmentList.as_view(), name='project_environment_list'),
    re_path(r'^(?P<pk>[0-9]+)/$', ProjectEnvironmentDetail.as_view(), name='project_environment_detail'),
    re_path(r'^(?P<pk>[0-9]+)/activity_stream/$', ProjectEnvironmentActivityStreamList.as_view(), name='project_environment_activity_stream_list'),
    re_path(r'^(?P<pk>[0-9]+)/playbooks/$', ProjectEnvironmentPlaybooks.as_view(), name='project_environment_playbooks'),
    re_path(r'^(?P<pk>[0-9]+)/credentials/$', ProjectEnvironmentCredentialsList.as_view(), name='project_environment_credentials_list'),
    re_path(r'^(?P<pk>[0-9]+)/versions/$', ProjectEnvironmentVersionsList.as_view(), name='project_environment_versions_list'),
    re_path(r'^(?P<pk>[0-9]+)/deployments/$', ProjectEnvironmentDeploymentsList.as_view(), name='project_environment_deployments_list'),
]

version_urls = [
    re_path(r'^$', ProjectEnvironmentVersionList.as_view(), name='project_environment_version_list'),
    re_path(r'^(?P<pk>[0-9]+)/$', ProjectEnvironmentVersionDetail.as_view(), name='project_environment_version_detail'),
    re_path(r'^(?P<pk>[0-9]+)/approve/$', ProjectEnvironmentVersionApprove.as_view(), name='project_environment_version_approve'),
    re_path(r'^(?P<pk>[0-9]+)/deny/$', ProjectEnvironmentVersionDeny.as_view(), name='project_environment_version_deny'),
    re_path(r'^(?P<pk>[0-9]+)/cancel/$', ProjectEnvironmentVersionCancel.as_view(), name='project_environment_version_cancel'),
]

__all__ = ['urls', 'version_urls']
