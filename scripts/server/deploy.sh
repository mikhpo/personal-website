#!/bin/bash
#
# Деплой обновления приложения при systemd-развертывании (DEPLOY_MODE=systemd).
# Выполняется на сервере (в том числе из CI/CD через scripts/deploy.sh):
# 1. Вытягивание изменений из Git.
# 2. Обновление зависимостей и сборка фронтенда.
# 3. Переустановка systemd-юнита и конфигурации сайта nginx
#    из шаблонов репозитория.
# 4. Перезапуск приложения и nginx.
# Миграции и collectstatic выполняются юнитом при старте (ExecStartPre).

# Выйти в случае ошибки.
set -e

# Определение рабочих файлов проекта.
project_root="$(dirname "$(dirname "$(dirname "$(readlink -f "$0")")")")"
readonly dotenv="$project_root/.env"
readonly systemd_template="$project_root/scripts/server/systemd/personal-website.service.template"
readonly worker_systemd_template="$project_root/scripts/server/systemd/personal-website-worker.service.template"
readonly socket_template="$project_root/scripts/server/systemd/socket/personal-website.socket.template"
readonly nginx_template="$project_root/scripts/server/nginx/personal-website.conf.template"

# Имя экземпляра - последний компонент пути рабочего каталога:
# из него образуются имена юнитов, сокета и сайта nginx.
WEBSITE_NAME="$(basename "$project_root")"
readonly WEBSITE_NAME
readonly service_file="/etc/systemd/system/${WEBSITE_NAME}.service"
readonly worker_service_file="/etc/systemd/system/${WEBSITE_NAME}-worker.service"
readonly socket_file="/etc/systemd/system/${WEBSITE_NAME}.socket"
readonly sites_available="/etc/nginx/sites-available/$WEBSITE_NAME"
readonly UV_VERSION=0.13.6
cd "$project_root" || exit

#######################################
# Загрузить переменные окружения из .env файла
# или выйти, если файл не существует.
#######################################
function load_dotenv() {
    if [ -f "$dotenv" ]; then
        set -a
        # shellcheck disable=SC1090
        . "$dotenv"
        set +a
        echo "Переменные окружения загружены из файла $dotenv"
    else
        echo "Файл с переменными окружения $dotenv не существует" >&2
        exit 1
    fi
}

#######################################
# Обновить файлы проекта из основной ветки репозитория.
#######################################
function pull_repository() {
    git fetch origin
    git checkout main
    git pull
}

#######################################
# Обновить зависимости и собрать фронтенд.
# .env загружается до сборки: WEBPACK_PUBLIC_PATH определяет
# адрес бандлов в webpack-stats.json.
#######################################
function build_project() {
    npm install
    npm run build
    # Путь проверяется явно: в неинтерактивной среде .local/bin
    # может отсутствовать в PATH даже при установленном uv.
    if [ ! -x "$HOME/.local/bin/uv" ]; then
        echo "uv не найден, установка версии $UV_VERSION..."
        curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" | sh
    fi
    export PATH="$HOME/.local/bin:$PATH"
    uv sync --frozen --no-dev
    (cd backend && uv run --no-sync python manage.py compilemessages)
}

#######################################
# Переустановить systemd-юниты и конфигурацию сайта nginx
# из шаблонов репозитория (изменения шаблонов вступают
# в силу вместе с деплоем).
#######################################
function install_configs() {
    local user="${SUDO_USER:-$(id -un)}"
    export WORK_DIR="$project_root"
    export SERVICE_USER="$user"
    # Переменная объявлена readonly, присваивание в export привело бы к ошибке и прерыванию деплоя
    export WEBSITE_NAME
    export DOMAIN_NAME="$DOMAIN_NAME"
    export DJANGO_PORT="${DJANGO_PORT:-8000}"
    export STORAGE_ROOT="${STORAGE_ROOT:-$project_root/storage}"
    envsubst "\$WORK_DIR \$SERVICE_USER \$WEBSITE_NAME" <"$systemd_template" | sudo tee "$service_file" >/dev/null
    envsubst "\$WORK_DIR \$SERVICE_USER \$WEBSITE_NAME" <"$worker_systemd_template" | sudo tee "$worker_service_file" >/dev/null
    local site
    site="$(envsubst "\$DOMAIN_NAME \$DJANGO_PORT \$STORAGE_ROOT" <"$nginx_template")"
    if [ "${GUNICORN_BIND_MODE:-tcp}" = "socket" ]; then
        site="$(printf '%s\n' "$site" \
            | sed "s|^proxy_pass http://127.0.0.1:[0-9]*;|proxy_pass http://unix:/run/${WEBSITE_NAME}.sock;|")"
        envsubst "\$WEBSITE_NAME" <"$socket_template" | sudo tee "$socket_file" >/dev/null
    fi
    printf '%s\n' "$site" | sudo tee "$sites_available" >/dev/null
    case "${GUNICORN_BIND_MODE:-tcp}" in
        socket)
            sudo systemctl enable "${WEBSITE_NAME}.socket" "${WEBSITE_NAME}-worker.service"
            ;;
        *)
            sudo systemctl enable "${WEBSITE_NAME}.service" "${WEBSITE_NAME}-worker.service"
            ;;
    esac
    sudo systemctl daemon-reload
}

#######################################
# Последовательный вызов основных функций скрипта.
#######################################
function main() {
    load_dotenv
    pull_repository
    build_project
    install_configs
    bash "$project_root/scripts/server/restart.sh" -f
    bash "$project_root/scripts/cronjobs.sh"
}

main
