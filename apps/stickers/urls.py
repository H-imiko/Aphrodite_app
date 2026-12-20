from django.urls import path

from . import views

urlpatterns = [
    path("stickers/", views.mes_packs, name="mes_packs"),
    path("stickers/importer/", views.importer, name="importer_pack"),
    path("stickers/image/<int:pk>/", views.sticker_image, name="sticker_image"),
    path("stickers/<int:pk>/", views.pack_detail, name="pack_detail"),
    path("stickers/<int:pk>/enregistrer/", views.pack_enregistrer,
         name="pack_enregistrer"),
    path("stickers/<int:pk>/publier/", views.pack_publier,
         name="pack_publier"),
    path("stickers/<int:pk>/depublier/", views.pack_depublier,
         name="pack_depublier"),
    path("stickers/<int:pk>/telecharger/", views.pack_telecharger,
         name="pack_telecharger"),
    path("stickers/<int:pk>/supprimer/", views.pack_supprimer,
         name="pack_supprimer"),
]
