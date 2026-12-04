from fastapi import APIRouter
from .server import router as server_router
from .stats import router as stats_router
from .system import router as system_router
from .toolkit import router as toolkit_router
from .emby_items import router as emby_items_router
from .emby_users import router as emby_users_router
from .emby_libraries import router as emby_libraries_router
from .emby_config_backup import router as emby_backup_router
from .tmdb_lookup import router as tmdb_lookup_router
from .tmdb_search import router as tmdb_search_router
from .tmdb_lab import router as tmdb_lab_router
from .bangumi_lab import router as bangumi_lab_router
from .actor_lab import router as actor_lab_router
from .actors import router as actors_router
from .webhook import router as webhook_router
from .dedupe import router as dedupe_router
from .autotags import router as autotags_router
from .docker import router as docker_router
from .docker_compose import router as compose_router
from .pgsql import router as pgsql_router
from .navigation import router as navigation_router
from .bookmarks import router as bookmarks_router
from .ai_lab import router as ai_lab_router
from .playback_report import router as playback_report_router
from .emby_tasks import router as emby_tasks_router
from .appearance import router as appearance_router

from .auth import router as auth_router
from .session import router as session_router
from .backup import router as backup_router
from .notification import router as notification_router
from .terminal import router as terminal_router
from .files import router as files_router
from .expiry import router as expiry_router
from app.modules.image_builder import router as image_builder_router
from app.modules.recognition_words import router as recognition_words_router
from app.modules.cure_splitter import router as cure_splitter_router
from app.modules.repo_manager import router as repo_manager_router

router = APIRouter()

router.include_router(auth_router, prefix="/auth", tags=["Authentication"])
router.include_router(session_router, prefix="/auth", tags=["Session"])
router.include_router(terminal_router, prefix="/terminal", tags=["Terminal"])
router.include_router(expiry_router, prefix="/expiry", tags=["到期提醒"])
router.include_router(files_router, prefix="/files", tags=["FileManagement"])
router.include_router(notification_router, prefix="/notification", tags=["Notification"])
router.include_router(backup_router, prefix="/backup", tags=["Backup"])
router.include_router(server_router, prefix="/server", tags=["Server"])
router.include_router(stats_router, prefix="/stats", tags=["Stats"])
router.include_router(system_router, prefix="/system", tags=["System"])
router.include_router(toolkit_router, prefix="/toolkit", tags=["Toolkit"])
router.include_router(emby_items_router, prefix="/items", tags=["EmbyItems"])
router.include_router(emby_users_router, prefix="/emby-users", tags=["EmbyUsers"])
router.include_router(emby_libraries_router, prefix="/emby-libraries", tags=["EmbyLibraries"])
router.include_router(emby_backup_router, prefix="/emby-backup", tags=["EmbyBackup"])
router.include_router(tmdb_lookup_router, prefix="/tmdb", tags=["TMDBLookup"])
router.include_router(tmdb_search_router, prefix="/tmdb-search", tags=["TMDBSearch"])
router.include_router(tmdb_lab_router, prefix="/tmdb-lab", tags=["TMDB 实验室"])
router.include_router(bangumi_lab_router, prefix="/bangumi_lab", tags=["Bangumi 实验室"])
router.include_router(actor_lab_router, prefix="/actor-lab", tags=["演员实验室"])
router.include_router(actors_router, prefix="/actors", tags=["Actors"])
router.include_router(webhook_router, prefix="/webhook", tags=["Webhook"])
router.include_router(dedupe_router, prefix="/dedupe", tags=["Dedupe"])
router.include_router(autotags_router, prefix="/autotags", tags=["AutoTags"])
router.include_router(docker_router, prefix="/docker", tags=["Docker"])
router.include_router(compose_router, prefix="/docker/compose", tags=["DockerCompose"])
router.include_router(pgsql_router, prefix="/pgsql", tags=["PostgreSQL"])
router.include_router(navigation_router, prefix="/navigation", tags=["Navigation"])
router.include_router(bookmarks_router, prefix="/bookmarks", tags=["Bookmarks"])
router.include_router(image_builder_router, prefix="/image-builder", tags=["ImageBuilder"])
router.include_router(recognition_words_router, prefix="/recognition-words", tags=["识别词生成器"])
router.include_router(cure_splitter_router, prefix="/cure-splitter", tags=["番剧分季拆分"])
router.include_router(repo_manager_router, prefix="/repo-manager", tags=["代码仓库"])
router.include_router(ai_lab_router, prefix="/ai", tags=["AI 实验室"])
router.include_router(playback_report_router, prefix="/playback-report", tags=["PlaybackReport"])
router.include_router(emby_tasks_router, prefix="/emby-tasks", tags=["EmbyTasks"])
router.include_router(appearance_router, prefix="/appearance", tags=["Appearance"])

@router.get("/status")
async def get_status():
    return {"status": "online"}
