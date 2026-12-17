"""Фоновые задачи приложения галереи."""

from django.tasks import task

from gallery.models import Photo
from gallery.services import ensure_photo_images


@task
def generate_photo_images(photo_pk: int) -> None:
    """Сгенерировать миниатюру и превью фотографии.

    Задача выполняется воркером huey после загрузки или изменения
    фотографии. Если фотография удалена до выполнения задачи,
    генерация пропускается.
    """
    try:
        photo = Photo.objects.get(pk=photo_pk)
    except Photo.DoesNotExist:
        return
    ensure_photo_images(photo)
