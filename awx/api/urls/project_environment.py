from django.urls import re_path

from awx.api.views import (
    ProjectEnvironmentList,
    ProjectEnvironmentDetail,
    ProjectEnvironmentActivityStreamList,
    ProjectEnvironmentCredentialsList,
    ProjectEnvironmentPlaybooks,
)

urls = [
    re_path(r'^$', ProjectEnvironmentList.as_view(), name='project_environment_list'),
    re_path(r'^(?P<pk>[0-9]+)/$', ProjectEnvironmentDetail.as_view(), name='project_environment_detail'),
    re_path(r'^(?P<pk>[0-9]+)/activity_stream/$', ProjectEnvironmentActivityStreamList.as_view(), name='project_environment_activity_stream_list'),
    re_path(r'^(?P<pk>[0-9]+)/playbooks/$', ProjectEnvironmentPlaybooks.as_view(), name='project_environment_playbooks'),
    re_path(r'^(?P<pk>[0-9]+)/credentials/$', ProjectEnvironmentCredentialsList.as_view(), name='project_environment_credentials_list'),
]

__all__ = ['urls']
