#!/bin/bash
#
# Скрипт для развертывания обновления через Docker. Выполняется на сервере (в том числе из CI/CD): обновляет файлы
# проекта, подготавливает каталоги и свежие образы, пересоздает изменившиеся контейнеры. По умолчанию образы загружаются
# из реестра. При BUILD_IMAGE=True в .env образ приложения собирается на сервере из файлов рабочей копии, а из реестра
# загружаются только образы инфраструктурных сервисов. Образы готовятся до пересоздания, поэтому простой проекта
# ограничен временем перезапуска изменившихся сервисов.
# Именованные тома (postgres-data, rustfs-data) переживают пересоздание.

# Выйти в случае ошибки.
set -e

#######################################
# Определить доступную команду Docker Compose.
# Приоритет отдается плагину V2 (`docker compose`), в случае его отсутствия используется V1 (`docker-compose`).
# Возвращает строку с командой через stdout.
#######################################
function detect_compose_cmd() {
    if docker compose version >/dev/null 2>&1; then
        echo "docker compose"
    elif command -v docker-compose >/dev/null 2>&1; then
        echo "docker-compose"
    else
        echo "Ошибка: Docker Compose не найден. Установите плагин docker-compose-plugin или Docker Compose V1." >&2
        exit 1
    fi
}

COMPOSE_CMD="$(detect_compose_cmd)"
readonly COMPOSE_CMD

# Определение рабочих файлов проекта.
project_root="$(dirname "$(dirname "$(dirname "$(readlink -f "$0")")")")"
readonly dotenv="$project_root/.env"
cd "$project_root" || exit

#######################################
# Загрузить переменные окружения из .env файла или выйти, если файл не существует.
#######################################
function load_dotenv() {
    if [ -f "$dotenv" ]; then
        set -a
        # shellcheck disable=SC1090
        . "$dotenv"
        set +a
        echo "Переменные окружения загружены из файла $dotenv"
    else
        echo "Файл с переменными окружения $dotenv не существует"
        exit 1
    fi
}

#######################################
# Обновить файлы проекта из основной ветки репозитория.
# Необходимо для получения актуальных версий compose.yaml и скриптов.
#######################################
function pull_repository() {
    git fetch origin
    git checkout main
    git pull
}

#######################################
# Создать каталоги хоста для bind-mounts Docker Compose.
# Каталоги создаются заранее с корректными правами, иначе Docker создает их от имени пользователя root.
#######################################
function create_docker_directories() {
    echo "Создание директорий для Docker volumes..."
    mkdir -p "$project_root/storage"
    mkdir -p "$project_root/static"
    mkdir -p "$project_root/backups"
    mkdir -p "$project_root/logs"
    mkdir -p "$project_root/temp"
    mkdir -p "$project_root/nginx/letsencrypt"
    mkdir -p "$project_root/nginx/acme-webroot"
    mkdir -p "${HOME}/.postgresql"
}

#######################################
# Загрузить свежие образы инфраструктурных сервисов с учетом активных профилей.
# Сервисы приложения исключаются: оба работают на одном образе, секция build объявлена только в application, поэтому
# worker без секции build при загрузке подменил бы тег собранного образа. Недоступный реестр не прерывает деплой: при
# отсутствии локального образа ошибку выдаст compose_up.
#######################################
function compose_pull_infrastructure() {
    local service_list
    service_list="$($COMPOSE_CMD config --services)"
    local services
    services="$(echo "$service_list" | grep -vxE 'application|worker' | tr '\n' ' ')"
    if [ -z "$services" ]; then
        return
    fi
    # shellcheck disable=SC2086
    if ! $COMPOSE_CMD pull $services; then
        echo "Предупреждение: образы инфраструктурных сервисов не загружены, используются локальные образы." >&2
    fi
}

#######################################
# Подготовить свежие образы сервисов согласно переменной BUILD_IMAGE.
#######################################
function update_images() {
    case "$(echo "${BUILD_IMAGE:-}" | tr '[:upper:]' '[:lower:]')" in
        true | 1 | yes | y)
            # Флаг --pull не используется: базовые образы берутся из локального хранилища без обращения к реестру.
            $COMPOSE_CMD build
            compose_pull_infrastructure
            ;;
        *)
            $COMPOSE_CMD pull
            ;;
    esac
}

#######################################
# Запустить контейнеры в фоновом режиме.
# Пересоздаются только сервисы, у которых изменился образ или конфигурация.
#######################################
function compose_up() {
    $COMPOSE_CMD up -d
    $COMPOSE_CMD ps
}

#######################################
# Удалить неиспользуемые образы проекта.
# Фильтр по метке образа приложения ограничивает очистку этим проектом: глобальный prune затронул бы образы других
# проектов мультипроектного хоста.
# Флаг --force отключает запрос подтверждения - скрипт выполняется неинтерактивно (CI/CD, cron).
#######################################
function prune_images() {
    docker image prune --force \
        --filter "label=org.opencontainers.image.title=personal-website"
}

#######################################
# Последовательный вызов основных функций скрипта.
#######################################
function main() {
    load_dotenv
    pull_repository
    create_docker_directories
    update_images
    compose_up
    prune_images
}

main
