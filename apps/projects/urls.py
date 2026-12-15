"""
URL patterns for projects app.
"""
from django.urls import path
from . import views

app_name = 'projects'

urlpatterns = [
    path('', views.project_list, name='list'),
    path('new/', views.project_create, name='create'),
    path('<int:pk>/', views.project_detail, name='detail'),
    path('<int:pk>/edit/', views.project_edit, name='edit'),
    path('<int:pk>/progress-bill/', views.progress_bill, name='progress_bill'),
    path('<int:pk>/report/pdf/', views.project_report_pdf, name='report_pdf'),
]
