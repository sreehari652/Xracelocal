from django.urls import path
from . import views







urlpatterns = [
    path('', views.tag_manager_page, name='tag-manager-page'),
    path('broadcast-screen/', views.broadcast_screen, name='broadcast-screen'),
    path('local-track-fbx/', views.local_track_fbx, name='local-track-fbx'),
    path('track-fbx-proxy/', views.track_fbx_proxy, name='track-fbx-proxy'),
]