"""
URL patterns for dashboard app.
"""
from django.urls import path
from . import views

app_name = 'dashboard'

urlpatterns = [
    path('', views.dashboard, name='home'),
    path('review/', views.review_queue, name='review'),
    path('review/action/', views.review_action, name='review_action'),
]
