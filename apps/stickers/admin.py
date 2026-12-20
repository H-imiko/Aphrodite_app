from django.contrib import admin

from .models import PackStickers, Sticker


class StickerInline(admin.TabularInline):
    model = Sticker
    extra = 0


@admin.register(PackStickers)
class PackStickersAdmin(admin.ModelAdmin):
    list_display = ("nom", "proprietaire", "type_source", "prix_cubis",
                    "item", "date_creation")
    list_filter = ("type_source",)
    search_fields = ("nom", "proprietaire__pseudo_whatsapp")
    inlines = [StickerInline]
