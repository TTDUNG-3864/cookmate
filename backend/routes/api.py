"""CookMate JSON API routes. All authorization is enforced here, server side."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import re
import time
import uuid
from typing import Any

from flask import Blueprint, current_app, jsonify, request, session

from backend.database.connection import check_database
from backend.database import comment_repository as comment_repo
from backend.database import nutrition_repository as nutrition_repo
from backend.database import repositories as repo
from backend.security.authentication import admin_required, current_user, login_required
from backend.security.validators import clean_text, safe_int, valid_email
from backend.services import admin_translation_service, editorial_service, nutrition_lookup_service
from backend.services.ai_search_service import search_online
from backend.services.chatbot_service import answer_message
from backend.services.comment_moderation_service import (
    EDITABLE_USER_STATUSES,
    CommentRateLimitError,
    CommentStateTransitionError,
    CommentValidationError,
    has_tamper_fields,
    moderate_comment_submission,
)
from backend.services.comment_normalizer import normalize_comment_text
from backend.services.multilingual_search_service import autocomplete_search as ml_autocomplete_search
from backend.services.multilingual_search_service import search_recipes as ml_search_recipes
from backend.services.nutrition_service import (
    NUTRIENT_FIELDS,
    build_synonym_map,
    calculate_recipe_nutrition,
    find_exact_or_alias_match,
    format_ingredient_record,
    sanitize_nutrient_value,
)
from backend.services.related_recipe_service import RelatedRecipeService

_RELATED_RECIPE_ID_RE = re.compile(r"\A[1-9][0-9]{0,9}\Z", re.ASCII)
_RELATED_LIMIT_RE = re.compile(r"\A[1-9][0-9]*\Z", re.ASCII)
_related_recipe_service = RelatedRecipeService()

api = Blueprint("api", __name__, url_prefix="/api")


def _body() -> dict[str, Any]:
    value=request.get_json(silent=True)
    return value if isinstance(value,dict) else {}


def _error(message: str, status: int = 400):
    return jsonify({"success":False,"error":message}),status


@api.get("/health")
def health():
    from backend.bansos_client import get_bansos_runtime_status
    from backend.gemini_manager import get_gemini_runtime_status

    check_database()
    counts = repo.get_statistics()
    return jsonify({
        "status": "ok",
        "service": "CookMate Flask API",
        "database": "mysql",
        "counts": counts,
        "bansos": get_bansos_runtime_status(),
        "gemini": get_gemini_runtime_status(),
    })


@api.get("/bootstrap")
def bootstrap():
    user=current_user()
    return jsonify(repo.get_bootstrap_payload(user["id"] if user else None))


@api.get("/auth/csrf")
def csrf_token():
    token=session.get("csrf_token")
    if not token:
        token=secrets.token_urlsafe(32); session["csrf_token"]=token
    return jsonify({"csrfToken":token})


@api.post("/auth/register")
def register():
    body=_body()
    try:
        name=clean_text(body.get("name") or body.get("fullName"),maximum=150,required=True)
        email=valid_email(body.get("email"))
        user=repo.register_user(name,email,str(body.get("password") or ""))
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:
        if getattr(exc,"errno",None)==1062:
            return _error("Email đã được sử dụng.",409)
        raise
    session.clear(); session.permanent=True; session["user_id"]=user["id"]
    token=secrets.token_urlsafe(32); session["csrf_token"]=token
    return jsonify({"success":True,"user":user,"csrfToken":token}),201


@api.post("/auth/login")
def login():
    body=_body()
    try:
        email=valid_email(body.get("email"))
        password=str(body.get("password") or "")
        if not password:
            return _error("Vui lòng nhập mật khẩu.")
        user=repo.authenticate_user(email,password)
    except PermissionError as exc:
        return _error(str(exc),403)
    except ValueError as exc:
        return _error(str(exc))
    if not user:
        return _error("Email hoặc mật khẩu không đúng.",401)
    session.clear(); session.permanent=True; session["user_id"]=user["id"]
    token=secrets.token_urlsafe(32); session["csrf_token"]=token
    return jsonify({"success":True,"user":user,"csrfToken":token})


@api.post("/auth/logout")
def logout():
    session.clear()
    return jsonify({"success":True})


@api.get("/auth/me")
def auth_me():
    return jsonify({"authenticated":bool(current_user()),"user":current_user(),"csrfToken":session.get("csrf_token","")})


def _handle_password_reset_otp_request():
    body=_body()
    try:
        email=valid_email(body.get("email"))
    except ValueError:
        return _error("Email không hợp lệ.",400)

    limiter=current_app.extensions.get("otp_rate_limiter")
    if limiter is not None:
        allowed=limiter.check_and_record(
            email,
            request.remote_addr or "unknown",
            secret_key=str(current_app.config["SECRET_KEY"]),
            cooldown_seconds=int(current_app.config.get("OTP_RESEND_COOLDOWN_SECONDS",60)),
            max_requests=int(current_app.config.get("OTP_RATE_LIMIT_MAX_REQUESTS",5)),
            window_seconds=int(current_app.config.get("OTP_RATE_LIMIT_WINDOW_SECONDS",900)),
            ip_max_requests=int(current_app.config.get("OTP_IP_RATE_LIMIT_MAX",30)),
            ip_window_seconds=int(current_app.config.get("OTP_IP_RATE_LIMIT_WINDOW_SECONDS",300)),
        )
        if not allowed:
            return _error("Bạn thao tác quá nhanh. Vui lòng thử lại sau ít phút.",429)

    issued=None
    for attempt in range(5):
        try:
            issued=repo.create_password_reset_otp(
                email,
                secret_key=str(current_app.config["SECRET_KEY"]),
                otp_length=int(current_app.config.get("OTP_LENGTH",6)),
                expiry_minutes=int(current_app.config.get("OTP_EXPIRY_MINUTES",5)),
            )
            break
        except Exception as exc:
            if getattr(exc,"errno",None) not in (1213,1205) or attempt==4:
                raise
            time.sleep(0.005*(attempt+1)+secrets.randbelow(10)*0.001)

    if issued is not None and bool(current_app.config.get("DEMO_MODE",False)):
        banner=(
            f"{'=' * 50}\n"
            f"[COOKMATE DEMO MODE] Password Reset OTP\n"
            f"Email: {issued['email']}\n"
            f"OTP: {issued['otp']}\n"
            f"Expires in: {issued['expiry_minutes']} minutes\n"
            f"{'=' * 50}"
        )
        print(banner,flush=True)

    return jsonify({
        "success":True,
        "message":"Nếu email tồn tại trong hệ thống, mã xác minh đã được cấp.",
    })


@api.post("/auth/forgot-password")
def forgot_password():
    return _handle_password_reset_otp_request()


@api.post("/auth/resend-otp")
def resend_otp():
    return _handle_password_reset_otp_request()


@api.post("/auth/verify-otp")
def verify_otp():
    if str(current_app.config.get("APP_ENV") or "development").strip().lower()=="production" and not request.is_secure:
        return _error("Chỉ hỗ trợ khôi phục mật khẩu qua kết nối HTTPS trong môi trường production.",403)
    body=_body()
    try:
        email=valid_email(body.get("email"))
    except ValueError:
        return _error("Email không hợp lệ.",400)

    otp_len=max(6,int(current_app.config.get("OTP_LENGTH",6)))
    raw_otp=body.get("otp")
    if not isinstance(raw_otp,str) or any(ord(ch)<32 or ord(ch)==127 for ch in raw_otp):
        return _error("Mã xác minh phải gồm đúng 6 chữ số.",400)
    otp=raw_otp.strip(" ")
    if not re.fullmatch(rf"[0-9]{{{otp_len}}}",otp):
        return _error("Mã xác minh phải gồm đúng 6 chữ số.",400)

    result=repo.verify_password_reset_otp(
        email,
        otp,
        secret_key=str(current_app.config["SECRET_KEY"]),
        max_attempts=int(current_app.config.get("OTP_MAX_ATTEMPTS",5)),
        temp_password_length=int(current_app.config.get("TEMP_PASSWORD_LENGTH",16)),
    )
    if not result.get("ok"):
        return _error(str(result.get("error") or "Mã xác minh không hợp lệ."),int(result.get("status") or 400))

    return jsonify({
        "success":True,
        "message":"Khôi phục mật khẩu thành công",
        "temporary_password":result["temporary_password"],
    })


@api.post("/auth/change-password")
@login_required
def change_password():
    body=_body(); user=current_user()
    raw_current=body.get("current_password")
    raw_new=body.get("new_password")
    raw_confirm=body.get("confirm_password")
    current_password=raw_current if isinstance(raw_current,str) else ""
    new_password=raw_new if isinstance(raw_new,str) else ""
    confirm_password=raw_confirm if isinstance(raw_confirm,str) else ""
    try:
        repo.change_user_password(
            user["id"],
            current_password,
            new_password,
            confirm_password,
        )
    except PermissionError as exc:
        session.clear()
        return _error(str(exc),403)
    except ValueError as exc:
        return _error(str(exc),400)
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    token = secrets.token_urlsafe(32)
    session["csrf_token"] = token
    return jsonify({"success":True,"message":"Đổi mật khẩu thành công.","csrfToken":token})


@api.post("/auth/force-change-password")
@login_required
def force_change_password():
    body=_body(); user=current_user()
    raw_new=body.get("new_password")
    raw_confirm=body.get("confirm_password")
    new_password=raw_new if isinstance(raw_new,str) else ""
    confirm_password=raw_confirm if isinstance(raw_confirm,str) else ""
    try:
        updated=repo.force_change_user_password(
            user["id"],
            new_password,
            confirm_password,
        )
    except PermissionError as exc:
        session.clear()
        return _error(str(exc),403)
    except ValueError as exc:
        return _error(str(exc),400)
    session.clear()
    session.permanent = True
    session["user_id"] = updated["id"] if isinstance(updated, dict) and updated.get("id") else user["id"]
    token = secrets.token_urlsafe(32)
    session["csrf_token"] = token
    return jsonify({
        "success":True,
        "message":"Mật khẩu đã được cập nhật thành công",
        "user":updated,
        "csrfToken":token,
    })


@api.put("/users/profile")
@login_required
def update_profile():
    body=_body(); user=current_user()
    try:
        updated=repo.update_user_profile(user["id"],body)
        return jsonify({"success":True,"user":updated})
    except ValueError as exc:
        return _error(str(exc))


@api.post("/recommendations/match")
def recommendations():
    body=_body()
    ids=body.get("ingredientIds") or []
    names=body.get("ingredientNames") or []
    if not isinstance(ids,list) or not isinstance(names,list):
        return _error("ingredientIds and ingredientNames must be lists.")
    try:
        payload=repo.match_dishes_detailed(ids,names)
    except (TypeError,ValueError):
        return _error("Danh sách nguyên liệu không hợp lệ.")
    return jsonify(payload)


@api.get("/recipes")
def recipes():
    filters={}
    if request.args.get("categoryId","").isdigit(): filters["category_id"]=int(request.args["categoryId"])
    if request.args.get("dishId","").isdigit(): filters["dish_id"]=int(request.args["dishId"])
    if request.args.get("q") or request.args.get("search"): filters["q"]=request.args.get("q") or request.args.get("search")
    if request.args.get("holiday"): filters["occasion"]=request.args["holiday"]
    if request.args.get("difficulty"): filters["difficulty"]=request.args["difficulty"]
    if request.args.get("maxTime","").isdigit(): filters["max_time"]=int(request.args["maxTime"])
    if request.args.get("featured") is not None: filters["featured"]=request.args.get("featured").lower() in ("1","true","yes")
    data=repo.list_recipes(filters)
    return jsonify({"recipes":data,"total":len(data)})


@api.get("/recipes/search")
def recipes_search():
    q = str(request.args.get("q") or request.args.get("search") or "").strip()
    mode = str(request.args.get("mode") or "auto").strip().lower()
    operator = str(request.args.get("operator") or "AND").strip().upper()

    raw_ing_list = request.args.getlist("ingredientIds") or request.args.getlist("ingredientId")
    ing_ids: list[str] = []
    for raw_entry in raw_ing_list:
        for part in str(raw_entry or "").split(","):
            p = part.strip()
            if p.isdigit():
                ing_ids.append(p)

    raw_excl_list = request.args.getlist("excludedIngredients")
    excluded_list: list[str] = []
    for raw_entry in raw_excl_list:
        for part in str(raw_entry or "").split(","):
            p = part.strip()
            if p:
                excluded_list.append(p)

    category_id = int(request.args["categoryId"]) if request.args.get("categoryId", "").isdigit() else None
    occasion = request.args.get("occasion") or None
    holiday = request.args.get("holiday") or None
    difficulty = request.args.get("difficulty") or None
    max_time = int(request.args["maxTime"]) if request.args.get("maxTime", "").isdigit() else None
    min_time = int(request.args["minTime"]) if request.args.get("minTime", "").isdigit() else None

    featured_raw = request.args.get("featured")
    featured = (featured_raw.lower() in ("1", "true", "yes")) if featured_raw is not None else None
    clarified_raw = request.args.get("clarified")
    clarified = bool(clarified_raw and clarified_raw.lower() in ("1", "true", "yes"))

    sort = str(request.args.get("sort") or "relevance").strip().lower()
    try:
        page = safe_int(request.args.get("page", 1), minimum=1, maximum=10000, default=1)
        limit = safe_int(request.args.get("limit", 20), minimum=1, maximum=100, default=20)
    except ValueError as exc:
        return _error(str(exc), 400)

    user = current_user()
    result = ml_search_recipes(
        q,
        mode=mode,
        operator=operator,
        ingredient_ids=ing_ids,
        excluded_ingredients=excluded_list or None,
        category_id=category_id,
        occasion=occasion,
        holiday=holiday,
        difficulty=difficulty,
        max_time=max_time,
        min_time=min_time,
        featured=featured,
        sort=sort,
        page=page,
        limit=limit,
        clarified=clarified,
        viewer_user_id=user["id"] if user else None,
        is_admin=bool(user and user.get("role") == "admin"),
    )
    return jsonify(result)


@api.get("/recipes/autocomplete")
def recipes_autocomplete():
    q = str(request.args.get("q") or "").strip()[:100]
    if not q:
        return jsonify({"suggestions": []})
    try:
        limit = safe_int(request.args.get("limit", 8), minimum=1, maximum=12, default=8)
    except ValueError:
        limit = 8
    item_type = str(request.args.get("type") or "").strip().lower() or None
    return jsonify(ml_autocomplete_search(q, limit=limit, item_type=item_type))


@api.get("/recipes/my")
@login_required
def my_recipes():
    data=repo.list_my_recipes(current_user()["id"])
    return jsonify({"recipes":data,"total":len(data)})


@api.get("/recipes/<recipe_id>/related")
def related_recipes(recipe_id: str):
    if not isinstance(recipe_id, str) or not _RELATED_RECIPE_ID_RE.fullmatch(recipe_id):
        return _error("ID công thức không hợp lệ.", 400)
    parsed_recipe_id = int(recipe_id)
    if parsed_recipe_id < 1 or parsed_recipe_id > 2_147_483_647:
        return _error("ID công thức không hợp lệ.", 400)

    if "limit" not in request.args:
        limit = 4
    else:
        raw_limit = request.args.get("limit")
        if raw_limit == "":
            limit = 4
        elif not isinstance(raw_limit, str) or not _RELATED_LIMIT_RE.fullmatch(raw_limit):
            return _error("Tham số limit phải là số nguyên từ 1 đến 4.", 400)
        else:
            limit = int(raw_limit)
            if limit < 1 or limit > 4:
                return _error("Tham số limit phải là số nguyên từ 1 đến 4.", 400)

    raw_debug = str(request.args.get("debug") or "").strip().lower()
    include_debug = False
    if raw_debug in ("1", "true"):
        user = current_user()
        if user and user.get("role") == "admin":
            include_debug = True

    try:
        result = _related_recipe_service.get_related_recipes(
            parsed_recipe_id,
            limit=limit,
            include_debug=include_debug,
        )
    except Exception as exc:
        errno = getattr(exc, "errno", None)
        current_app.logger.error(
            "Related recipes lookup failed (%s%s)",
            type(exc).__name__,
            f", errno={errno}" if errno else "",
        )
        return _error("Không thể tải danh sách công thức liên quan lúc này.", 503)

    if result is None:
        return _error("Không tìm thấy công thức công khai.", 404)
    return jsonify(result)


@api.get("/recipes/<int:recipe_id>")
def recipe_detail(recipe_id: int):
    user=current_user()
    recipe=repo.get_recipe(recipe_id)
    if not recipe:
        if user:
            mine=next((item for item in repo.list_my_recipes(user["id"]) if item["id"]==recipe_id),None)
            if mine:
                mine["ratingCount"]=int(mine.get("reviewCount") or 0)
                mine["userRating"]=None
                return jsonify(mine)
        return _error("Không tìm thấy công thức công khai.",404)
    if request.args.get("incrementView") in ("1","true"):
        recipe["views"]=repo.increment_recipe_views(recipe_id)
    recipe["ratingCount"]=int(recipe.get("reviewCount") or 0)
    recipe["userRating"]=repo.get_user_recipe_ratings(user["id"],[recipe_id]).get(recipe_id) if user else None
    return jsonify(recipe)


_ALLOWED_UPLOAD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def _detect_image_magic(data: bytes, orig_ext: str) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        if orig_ext and orig_ext not in (".jpg", ".jpeg"):
            raise repo.RecipeValidationError(
                "RECIPE_IMAGE_INVALID_FORMAT",
                "Định dạng file không khớp với nội dung ảnh JPEG.",
            )
        return ".jpeg" if orig_ext == ".jpeg" else ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if orig_ext and orig_ext != ".png":
            raise repo.RecipeValidationError(
                "RECIPE_IMAGE_INVALID_FORMAT",
                "Định dạng file không khớp với nội dung ảnh PNG.",
            )
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        if orig_ext and orig_ext != ".webp":
            raise repo.RecipeValidationError(
                "RECIPE_IMAGE_INVALID_FORMAT",
                "Định dạng file không khớp với nội dung ảnh WebP.",
            )
        return ".webp"
    raise repo.RecipeValidationError(
        "RECIPE_IMAGE_INVALID_FORMAT",
        "File tải lên không phải ảnh hợp lệ. Chỉ hỗ trợ JPG, JPEG, PNG và WebP.",
    )


def _save_uploaded_recipe_image(file_storage) -> str:
    raw_name = str(getattr(file_storage, "filename", "") or "").strip()
    orig_ext = Path(raw_name).suffix.lower() if raw_name else ""
    if orig_ext and orig_ext not in _ALLOWED_UPLOAD_EXTENSIONS:
        raise repo.RecipeValidationError(
            "RECIPE_IMAGE_INVALID_FORMAT",
            "Định dạng file không được phép. Chỉ chấp nhận JPG, JPEG, PNG và WebP.",
        )
    max_bytes = int(current_app.config.get("RECIPE_IMAGE_MAX_BYTES", 5 * 1024 * 1024))
    stream = getattr(file_storage, "stream", file_storage)
    try:
        stream.seek(0)
    except Exception:
        pass
    raw_bytes = stream.read(max_bytes + 1)
    if not raw_bytes:
        raise repo.RecipeValidationError(
            "RECIPE_IMAGE_INVALID_FORMAT",
            "File ảnh tải lên bị rỗng hoặc không hợp lệ.",
        )
    if len(raw_bytes) > max_bytes:
        raise repo.RecipeValidationError(
            "RECIPE_IMAGE_TOO_LARGE",
            "Dung lượng ảnh vượt quá giới hạn tối đa 5 MB.",
        )
    detected_ext = _detect_image_magic(raw_bytes, orig_ext)
    new_filename = f"{uuid.uuid4()}{detected_ext}"
    upload_dir = Path(
        str(current_app.config.get("RECIPE_UPLOAD_DIR") or (Path(current_app.root_path) / "static" / "uploads" / "recipes"))
    )
    upload_dir.mkdir(parents=True, exist_ok=True)
    target_path = upload_dir / new_filename
    target_path.write_bytes(raw_bytes)
    return f"static/uploads/recipes/{new_filename}"


def _parse_recipe_request() -> dict[str, Any]:
    content_type = str(request.content_type or "").lower()
    if content_type.startswith("multipart/form-data"):
        payload: dict[str, Any] = {}
        raw_payload = request.form.get("payload")
        if raw_payload:
            try:
                loaded = json.loads(raw_payload)
                if isinstance(loaded, dict):
                    payload.update(loaded)
            except (TypeError, ValueError):
                raise repo.RecipeValidationError("INVALID_PAYLOAD", "Dữ liệu biểu mẫu công thức không hợp lệ.")
        for key in (
            "title", "name", "slug", "description", "cuisine", "difficulty",
            "occasion", "image", "image_url", "imageUrl",
            "categoryId", "category_id", "servings", "prepTime", "prep_time",
            "cookTime", "cook_time", "calories", "protein", "carbs", "fat", "fiber",
        ):
            if key in request.form:
                val = request.form.get(key)
                if val is not None and (key not in payload or val != ""):
                    payload[key] = val
        for json_key in ("ingredients", "steps", "nutrition", "tags"):
            if json_key in request.form and request.form.get(json_key):
                try:
                    payload[json_key] = json.loads(request.form[json_key])
                except (TypeError, ValueError):
                    raise repo.RecipeValidationError("INVALID_PAYLOAD", f"Trường {json_key} không đúng định dạng JSON.")
        if not payload.get("title") and payload.get("name"):
            payload["title"] = payload["name"]

        upload = (
            request.files.get("image_file")
            or request.files.get("imageFile")
            or request.files.get("image")
            or request.files.get("file")
        )
        has_file = bool(upload and str(getattr(upload, "filename", "") or "").strip())
        raw_url = str(payload.get("image") or payload.get("image_url") or payload.get("imageUrl") or "").strip()
        if has_file and raw_url:
            raise repo.RecipeValidationError(
                "RECIPE_IMAGE_CONFLICT",
                "Không được gửi đồng thời cả file ảnh tải lên và URL hình ảnh.",
            )
        if has_file:
            saved_path = _save_uploaded_recipe_image(upload)
            payload["image"] = saved_path
            payload["image_url"] = saved_path
            payload["imageUrl"] = saved_path
        return payload

    payload = dict(_body())
    if not payload.get("title") and payload.get("name"):
        payload["title"] = payload["name"]
    return payload


@api.post("/recipes")
@login_required
def create_recipe():
    user=current_user()
    try:
        payload=_parse_recipe_request()
        recipe=repo.create_recipe(payload,user["id"],admin=user["role"]=="admin")
        return jsonify({"success":True,"recipe":recipe}),201
    except repo.RecipeValidationError as exc:
        return jsonify({"success":False,"error":exc.code,"message":exc.message}),400
    except ValueError as exc:
        return jsonify({"success":False,"error":str(exc),"message":str(exc)}),400


@api.put("/recipes/<int:recipe_id>")
@login_required
def update_recipe(recipe_id: int):
    user=current_user()
    try:
        payload=_parse_recipe_request()
        recipe=repo.update_recipe(recipe_id,user["id"],payload,admin=user["role"]=="admin")
        return jsonify({"success":True,"recipe":recipe}) if recipe else _error("Không tìm thấy công thức của bạn.",404)
    except repo.RecipeValidationError as exc:
        return jsonify({"success":False,"error":exc.code,"message":exc.message}),400
    except ValueError as exc:
        return jsonify({"success":False,"error":str(exc),"message":str(exc)}),400


@api.delete("/recipes/<int:recipe_id>")
@login_required
def delete_recipe(recipe_id: int):
    user=current_user()
    try:
        deleted=repo.delete_recipe(recipe_id,user["id"],admin=user["role"]=="admin")
    except PermissionError as exc:
        return _error(str(exc),403)
    if not deleted:
        return _error("Không tìm thấy công thức.",404)
    return jsonify({"success":True,"deletedId":recipe_id})


@api.get("/recipes/<int:recipe_id>/rating")
def get_recipe_rating(recipe_id: int):
    user=current_user()
    summary=repo.get_recipe_rating_summary(
        recipe_id,
        user["id"] if user else None,
        is_admin=bool(user and user.get("role")=="admin"),
    )
    if not summary:
        return _error("Không tìm thấy công thức.",404)
    return jsonify({"success":True,**summary})


@api.route("/recipes/<int:recipe_id>/rating", methods=["POST", "PUT"])
@login_required
def submit_recipe_rating(recipe_id: int):
    body=_body()
    user=current_user()
    try:
        result=repo.rate_recipe(recipe_id,user["id"],body.get("rating"))
        return jsonify({"success":True,**result})
    except LookupError as exc:
        return _error(str(exc),404)
    except PermissionError as exc:
        return jsonify({"success":False,"error":str(exc),"code":"SELF_RATING_FORBIDDEN"}),403
    except ValueError as exc:
        return _error(str(exc),400)


@api.get("/recipes/<int:recipe_id>/scale")
def scale_recipe(recipe_id: int):
    try:
        servings=safe_int(request.args.get("servings",4),minimum=1,maximum=50)
    except ValueError as exc:
        return _error(str(exc))
    result=repo.scale_recipe(recipe_id,servings)
    return jsonify(result) if result else _error("Không tìm thấy công thức công khai.",404)


@api.post("/recipes/ai-search")
def ai_search():
    try:
        body=_body()
        query=clean_text(body.get("query") or body.get("q") or body.get("dishName") or body.get("dish"),maximum=200,required=True)
        return jsonify(search_online(query))
    except ValueError as exc:
        return _error(str(exc))


@api.get("/categories")
def categories():
    rows=repo.list_categories()
    return jsonify({"categories":rows,"total":len(rows)})


@api.post("/categories")
@admin_required
def create_category():
    try: return jsonify({"success":True,"category":repo.save_category(_body())}),201
    except ValueError as exc: return _error(str(exc))


@api.put("/categories/<int:category_id>")
@admin_required
def update_category(category_id: int):
    try:
        row=repo.save_category(_body(),category_id)
        return jsonify({"success":True,"category":row}) if row else _error("Không tìm thấy danh mục.",404)
    except ValueError as exc: return _error(str(exc))


@api.delete("/categories/<int:category_id>")
@admin_required
def remove_category(category_id: int):
    return jsonify({"success":True,"deletedId":category_id}) if repo.delete_category(category_id) else _error("Không tìm thấy danh mục.",404)


@api.put("/categories/sync")
@admin_required
def sync_categories():
    body=_body();values=body.get("categories") or []
    if not isinstance(values,list):return _error("categories must be a list.")
    try:
        rows=repo.sync_categories(values);return jsonify({"success":True,"categories":rows})
    except ValueError as exc:return _error(str(exc))


@api.get("/ingredients")
def ingredients():
    rows=repo.list_ingredients()
    return jsonify({"ingredients":rows,"total":len(rows)})


@api.get("/ingredients/search")
def search_ingredients():
    query = str(request.args.get("q") or "").strip()
    try:
        limit = safe_int(request.args.get("limit", 15), minimum=1, maximum=30, default=15)
    except ValueError as exc:
        return _error(str(exc), 400)
    rows = nutrition_repo.search_ingredients_with_synonyms(query, limit=limit) if query else []
    return jsonify({"success": True, "query": query, "ingredients": rows, "total": len(rows)})


@api.post("/ingredients/lookup")
@login_required
def lookup_ingredient():
    body = _body()
    try:
        name = clean_text(body.get("name"), maximum=200, required=True)
    except ValueError as exc:
        return _error(str(exc), 400)
    unit = clean_text(body.get("unit"), maximum=40) or None
    force_retry = bool(body.get("forceRetry", body.get("force_retry", False)))
    result = nutrition_lookup_service.lookup_or_create_ingredient(
        name,
        preferred_unit=unit,
        allow_external=True,
        force_retry=force_retry,
    )
    return jsonify(result)


@api.post("/ingredients")
@admin_required
def create_ingredient():
    try:
        return jsonify({"success":True,"ingredient":repo.save_ingredient(_body())}),201
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:
        if getattr(exc,"errno",None)==1062:
            return _error("Tên nguyên liệu đã tồn tại.",409)
        raise


@api.put("/ingredients/<int:ingredient_id>")
@admin_required
def update_ingredient(ingredient_id: int):
    try:
        row=repo.save_ingredient(_body(),ingredient_id)
        return jsonify({"success":True,"ingredient":row}) if row else _error("Không tìm thấy nguyên liệu.",404)
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:
        if getattr(exc,"errno",None)==1062:
            return _error("Tên nguyên liệu đã tồn tại.",409)
        raise


@api.delete("/ingredients/<int:ingredient_id>")
@admin_required
def remove_ingredient(ingredient_id: int):
    return jsonify({"success":True,"deletedId":ingredient_id}) if repo.delete_ingredient(ingredient_id) else _error("Không tìm thấy nguyên liệu hoặc nguyên liệu đang được dùng.",409)


@api.put("/ingredients/sync")
@admin_required
def sync_ingredients():
    body=_body();values=body.get("ingredients") or []
    if not isinstance(values,list):return _error("ingredients must be a list.")
    try:
        rows=repo.sync_ingredients(values);return jsonify({"success":True,"ingredients":rows})
    except ValueError as exc:return _error(str(exc))


@api.get("/favorites")
@login_required
def favorites():
    rows=repo.list_favorite_recipes(current_user()["id"])
    return jsonify({"favorites":[item["id"] for item in rows],"recipes":rows,"total":len(rows)})


@api.post("/favorites/toggle")
@login_required
def favorites_toggle():
    try:
        recipe_id=safe_int(_body().get("recipeId"),minimum=1,maximum=2_147_483_647)
        return jsonify({"success":True,**repo.toggle_favorite(current_user()["id"],recipe_id)})
    except ValueError as exc:
        return _error(str(exc),404 if "không tìm thấy" in str(exc).lower() else 400)


@api.get("/admin/pending-recipes")
@admin_required
def admin_pending_recipes():
    rows=repo.list_pending_recipes()
    return jsonify({"recipes":rows,"total":len(rows)})


@api.get("/admin/recipes")
@admin_required
def admin_all_recipes():
    status_param = request.args.get("status")
    rows=repo.list_all_recipes_admin(status_param)
    return jsonify({"recipes":rows,"total":len(rows)})


@api.get("/admin/recipes/<int:recipe_id>")
@admin_required
def admin_recipe_detail(recipe_id: int):
    row=repo.get_admin_recipe_review(recipe_id)
    return jsonify(row) if row else _error("Không tìm thấy công thức.",404)


@api.get("/admin/recipes/<int:recipe_id>/review")
@admin_required
def admin_recipe_review(recipe_id: int):
    row=repo.get_admin_recipe_review(recipe_id)
    return jsonify(row) if row else _error("Không tìm thấy công thức.",404)


@api.delete("/admin/recipes/<int:recipe_id>")
@admin_required
def admin_delete_recipe(recipe_id: int):
    deleted=repo.delete_recipe(recipe_id,current_user()["id"],admin=True)
    if not deleted:
        return _error("Không tìm thấy công thức.",404)
    return jsonify({"success":True,"deletedId":recipe_id,"message":"Đã xóa công thức thành công"})


def _approve_recipe_action(recipe_id: int):
    try:
        row=repo.moderate_recipe(recipe_id,current_user()["id"],"APPROVED")
    except repo.EditorialApprovalBlockedError as exc:
        return _error(str(exc),409)
    return jsonify({"success":True,"recipe":row}) if row else _error("Công thức không còn ở trạng thái chờ duyệt.",409)


def _reject_recipe_action(recipe_id: int):
    reason=clean_text(_body().get("reason") or _body().get("rejectionReason") or "",maximum=500)
    row=repo.moderate_recipe(recipe_id,current_user()["id"],"REJECTED",reason=reason)
    return jsonify({"success":True,"recipe":row}) if row else _error("Công thức không còn ở trạng thái chờ duyệt.",409)


@api.post("/admin/recipes/<int:recipe_id>/approve")
@admin_required
def admin_approve_recipe(recipe_id: int):
    return _approve_recipe_action(recipe_id)


@api.post("/admin/recipes/<int:recipe_id>/reject")
@admin_required
def admin_reject_recipe(recipe_id: int):
    return _reject_recipe_action(recipe_id)


@api.post("/admin/recipes/<int:recipe_id>/clarify")
@admin_required
def admin_clarify_recipe(recipe_id: int):
    body = _body()
    raw_iid = body.get("ingredientId") if "ingredientId" in body else body.get("ingredient_id")
    ingredient_id: int | None = None
    if raw_iid is not None and str(raw_iid).strip() != "":
        try:
            ingredient_id = safe_int(raw_iid, minimum=1, maximum=2_147_483_647)
        except ValueError as exc:
            return _error(str(exc), 400)
    try:
        result = nutrition_repo.create_clarification_notification(
            recipe_id,
            current_user()["id"],
            str(body.get("message") or body.get("note") or ""),
            ingredient_id=ingredient_id,
        )
        return jsonify({"success": True, "notification": result, **result})
    except LookupError as exc:
        return _error(str(exc), 404)
    except ValueError as exc:
        return _error(str(exc), 400)


def _validate_admin_ingredient_payload(body: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(body)
    if "baseUnit" in body or "base_unit" in body:
        bu = str(body.get("baseUnit") or body.get("base_unit") or "").strip().lower()
        if bu and bu not in ("g", "ml"):
            raise ValueError("Đơn vị gốc (baseUnit) chỉ hỗ trợ 'g' hoặc 'ml'.")
    src_url = str(body.get("sourceUrl") or body.get("source_url") or "").strip()
    if src_url and not re.match(r"^https?://[^\s/$.?#].[^\s]*$", src_url, re.I):
        raise ValueError("URL nguồn tham khảo phải bắt đầu bằng http:// hoặc https://.")
    for field in NUTRIENT_FIELDS:
        if field in body:
            val = sanitize_nutrient_value(body.get(field), field, allow_none=True)
            max_allowed = 1000.0 if field == "calories" else 100.0
            if val is not None and val > max_allowed:
                raise ValueError(f"Giá trị {field} không được vượt quá {int(max_allowed)}.")
            cleaned[field] = val
    return cleaned


@api.get("/admin/ingredients")
@admin_required
def admin_list_ingredients():
    repo.ensure_schema_bootstrapped()
    status_filter = str(request.args.get("filter") or "all").strip()
    query = str(request.args.get("q") or "").strip()
    category = str(request.args.get("category") or "").strip()
    data = nutrition_repo.admin_list_ingredients(status_filter=status_filter, query=query, category=category)
    return jsonify({"success": True, **data})


@api.get("/admin/ingredients/<int:ingredient_id>")
@admin_required
def admin_ingredient_detail(ingredient_id: int):
    repo.ensure_schema_bootstrapped()
    detail = nutrition_repo.admin_get_ingredient_detail(ingredient_id)
    return jsonify({"success": True, **detail}) if detail else _error("Không tìm thấy nguyên liệu.", 404)


@api.post("/admin/ingredients")
@admin_required
def admin_create_ingredient():
    try:
        cleaned = _validate_admin_ingredient_payload(_body())
        result = nutrition_repo.admin_save_ingredient(cleaned, None, admin_id=current_user()["id"])
        return jsonify({"success": True, **result}), 201
    except ValueError as exc:
        return _error(str(exc), 400)
    except Exception as exc:
        if getattr(exc, "errno", None) == 1062:
            return _error("Tên nguyên liệu đã tồn tại.", 409)
        raise


@api.put("/admin/ingredients/<int:ingredient_id>")
@admin_required
def admin_update_ingredient(ingredient_id: int):
    try:
        cleaned = _validate_admin_ingredient_payload(_body())
        result = nutrition_repo.admin_save_ingredient(cleaned, ingredient_id, admin_id=current_user()["id"])
        return jsonify({"success": True, **result}) if result else _error("Không tìm thấy nguyên liệu.", 404)
    except ValueError as exc:
        return _error(str(exc), 400)
    except Exception as exc:
        if getattr(exc, "errno", None) == 1062:
            return _error("Tên nguyên liệu đã tồn tại.", 409)
        raise


@api.post("/admin/ingredients/<int:ingredient_id>/verify")
@admin_required
def admin_verify_ingredient(ingredient_id: int):
    try:
        cleaned = _validate_admin_ingredient_payload(_body())
        result = nutrition_repo.admin_verify_ingredient(ingredient_id, current_user()["id"], cleaned)
        return jsonify({"success": True, **result}) if result else _error("Không tìm thấy nguyên liệu.", 404)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/ingredients/<int:ingredient_id>/reject")
@admin_required
def admin_reject_ingredient(ingredient_id: int):
    reason = str(_body().get("reason") or "")
    result = nutrition_repo.admin_reject_ingredient(ingredient_id, current_user()["id"], reason=reason)
    return jsonify({"success": True, **result}) if result else _error("Không tìm thấy nguyên liệu.", 404)


@api.post("/admin/ingredients/<int:ingredient_id>/retry-lookup")
@admin_required
def admin_retry_ingredient_lookup(ingredient_id: int):
    result = nutrition_lookup_service.retry_ingredient_lookup(ingredient_id)
    return jsonify({"success": True, **result}) if result else _error("Không tìm thấy nguyên liệu.", 404)


@api.get("/notifications")
@login_required
def user_notifications():
    rows = nutrition_repo.get_user_notifications(current_user()["id"])
    unread_count = sum(1 for item in rows if not item.get("isRead"))
    return jsonify({"success": True, "notifications": rows, "unreadCount": unread_count, "total": len(rows)})


@api.post("/notifications/<int:notification_id>/read")
@login_required
def read_notification(notification_id: int):
    ok = nutrition_repo.mark_notification_read(notification_id, current_user()["id"])
    return jsonify({"success": True, "notificationId": notification_id}) if ok else _error("Không tìm thấy thông báo.", 404)


# Compatibility routes used by the retained admin pages. They share the same RBAC checks.
@api.post("/recipes/<int:recipe_id>/approve")
@admin_required
def approve_recipe_compat(recipe_id: int):
    return _approve_recipe_action(recipe_id)


@api.post("/recipes/<int:recipe_id>/reject")
@admin_required
def reject_recipe_compat(recipe_id: int):
    return _reject_recipe_action(recipe_id)


@api.get("/admin/users")
@admin_required
def admin_users():
    rows=repo.list_users()
    return jsonify({"users":rows,"total":len(rows)})


@api.put("/admin/users/<int:user_id>/status")
@admin_required
def admin_user_status(user_id: int):
    try:
        row=repo.set_user_status(user_id,str(_body().get("status") or ""))
        return jsonify({"success":True,"user":row}) if row else _error("Không tìm thấy tài khoản.",404)
    except ValueError as exc:
        return _error(str(exc))


@api.get("/admin/statistics")
@admin_required
def admin_statistics():
    return jsonify(repo.get_statistics())


@api.get("/admin/statistics/trends")
@admin_required
def admin_statistics_trends():
    granularity = request.args.get("granularity", "week")
    start_date = request.args.get("startDate") or request.args.get("start_date")
    end_date = request.args.get("endDate") or request.args.get("end_date")
    try:
        return jsonify(repo.get_admin_statistics_trends(granularity, start_date, end_date))
    except ValueError as exc:
        return _error(str(exc), 400)


@api.get("/admin/translations/stats")
@admin_required
def admin_translations_stats():
    return jsonify(admin_translation_service.get_translation_stats())


@api.get("/admin/translations")
@admin_required
def admin_translations_list():
    try:
        page = safe_int(request.args.get("page", 1), minimum=1, maximum=10000, default=1)
        limit = safe_int(request.args.get("limit", 20), minimum=1, maximum=100, default=20)
        data = admin_translation_service.list_translations(
            trans_type=str(request.args.get("type") or "recipe"),
            q=str(request.args.get("q") or ""),
            status=str(request.args.get("status") or "all"),
            source=str(request.args.get("source") or "all"),
            date_field=str(request.args.get("date_field") or "created_at"),
            date_from=str(request.args.get("date_from") or ""),
            date_to=str(request.args.get("date_to") or ""),
            page=page,
            limit=limit,
        )
        return jsonify(data)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.get("/admin/translations/<trans_type>/<int:trans_id>")
@admin_required
def admin_translation_detail(trans_type: str, trans_id: int):
    try:
        detail = admin_translation_service.get_translation_detail(trans_type, trans_id)
    except ValueError as exc:
        return _error(str(exc), 400)
    if not detail:
        return _error("Không tìm thấy bản dịch.", 404)
    return jsonify(detail)


@api.post("/admin/translations")
@admin_required
def admin_translation_create():
    user = current_user()
    try:
        item = admin_translation_service.create_translation(_body(), user["id"])
        return jsonify({"success": True, "item": item}), 201
    except LookupError as exc:
        return _error(str(exc), 404)
    except admin_translation_service.ConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.put("/admin/translations/<trans_type>/<int:trans_id>")
@admin_required
def admin_translation_update(trans_type: str, trans_id: int):
    user = current_user()
    try:
        item = admin_translation_service.update_translation(trans_type, trans_id, _body(), user["id"])
        return jsonify({"success": True, "item": item})
    except LookupError as exc:
        return _error(str(exc), 404)
    except admin_translation_service.ConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/translations/<trans_type>/<int:trans_id>/approve")
@admin_required
def admin_translation_approve(trans_type: str, trans_id: int):
    user = current_user()
    try:
        item = admin_translation_service.approve_translation(trans_type, trans_id, user["id"])
        return jsonify({"success": True, "item": item})
    except LookupError as exc:
        return _error(str(exc), 404)
    except admin_translation_service.ConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/translations/<trans_type>/<int:trans_id>/reject")
@admin_required
def admin_translation_reject(trans_type: str, trans_id: int):
    user = current_user()
    reason = clean_text(_body().get("reason") or "", maximum=500)
    try:
        item = admin_translation_service.reject_translation(trans_type, trans_id, reason, user["id"])
        return jsonify({"success": True, "item": item})
    except LookupError as exc:
        return _error(str(exc), 404)
    except admin_translation_service.ConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/translations/<trans_type>/<int:trans_id>/deactivate")
@admin_required
def admin_translation_deactivate(trans_type: str, trans_id: int):
    user = current_user()
    try:
        item = admin_translation_service.deactivate_translation(trans_type, trans_id, user["id"])
        return jsonify({"success": True, "item": item})
    except LookupError as exc:
        return _error(str(exc), 404)
    except admin_translation_service.ConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/translations/<trans_type>/<int:trans_id>/restore")
@admin_required
def admin_translation_restore(trans_type: str, trans_id: int):
    user = current_user()
    try:
        item = admin_translation_service.restore_translation(trans_type, trans_id, user["id"])
        return jsonify({"success": True, "item": item})
    except LookupError as exc:
        return _error(str(exc), 404)
    except admin_translation_service.ConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/translations/<trans_type>/<int:trans_id>/retry")
@admin_required
def admin_translation_retry(trans_type: str, trans_id: int):
    try:
        res = admin_translation_service.retry_translation(trans_type, trans_id)
    except LookupError as exc:
        return _error(str(exc), 404)
    except ValueError as exc:
        return _error(str(exc), 400)
    if not res.get("ok"):
        return jsonify({"success": False, "error": res.get("error") or "Thử dịch lại AI thất bại.", "item": res.get("item")}), 502
    return jsonify({"success": True, "item": res.get("item")})


@api.get("/admin/editorial/stats")
@admin_required
def admin_editorial_stats():
    return jsonify(editorial_service.get_editorial_stats())


@api.get("/admin/editorial")
@admin_required
def admin_editorial_list():
    try:
        page = safe_int(request.args.get("page", 1), minimum=1, maximum=10000, default=1)
        limit = safe_int(request.args.get("limit", 20), minimum=1, maximum=100, default=20)
        data = editorial_service.list_editorial_queue(
            q=str(request.args.get("q") or ""),
            editorial_status=str(request.args.get("editorial_status") or request.args.get("status") or "all"),
            priority=str(request.args.get("priority") or "all"),
            queue_group=str(request.args.get("queue_group") or request.args.get("group") or "all"),
            page=page,
            limit=limit,
        )
        return jsonify(data)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.get("/admin/editorial/<int:recipe_id>")
@admin_required
def admin_editorial_detail(recipe_id: int):
    detail = editorial_service.get_editorial_detail(recipe_id)
    if not detail:
        return _error("Không tìm thấy công thức cần biên tập.", 404)
    return jsonify(detail)


@api.put("/admin/editorial/<int:recipe_id>/draft")
@admin_required
def admin_editorial_save_draft(recipe_id: int):
    user = current_user()
    try:
        detail = editorial_service.save_editorial_draft(recipe_id, _body(), user["id"])
        return jsonify({"success": True, "detail": detail})
    except LookupError as exc:
        return _error(str(exc), 404)
    except editorial_service.EditorialConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/editorial/<int:recipe_id>/apply")
@admin_required
def admin_editorial_apply(recipe_id: int):
    user = current_user()
    body = _body()
    mode = str(body.get("mode") or "apply_approved").strip()
    note = clean_text(body.get("note") or body.get("editorNote") or "", maximum=1000)
    draft_payload = body.get("payload") if isinstance(body.get("payload"), dict) else None
    try:
        detail = editorial_service.apply_editorial_change(
            recipe_id,
            user["id"],
            mode=mode,
            payload=draft_payload,
            note=note,
        )
        return jsonify({"success": True, "detail": detail})
    except LookupError as exc:
        return _error(str(exc), 404)
    except editorial_service.EditorialConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/editorial/<int:recipe_id>/reject")
@admin_required
def admin_editorial_reject(recipe_id: int):
    user = current_user()
    body = _body()
    reason = clean_text(body.get("reason") or body.get("rejectionReason") or "", maximum=500)
    note = clean_text(body.get("note") or body.get("editorNote") or "", maximum=1000)
    try:
        detail = editorial_service.reject_editorial_item(
            recipe_id,
            user["id"],
            reason=reason,
            note=note,
        )
        return jsonify({"success": True, "detail": detail})
    except LookupError as exc:
        return _error(str(exc), 404)
    except editorial_service.EditorialConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.post("/admin/editorial/<int:recipe_id>/rollback")
@admin_required
def admin_editorial_rollback(recipe_id: int):
    user = current_user()
    body = _body()
    raw_rev_id = body.get("revisionId") if body.get("revisionId") is not None else body.get("revision_id")
    if raw_rev_id is None or str(raw_rev_id).strip() == "":
        return _error("Vui lòng chọn phiên bản cần khôi phục (revisionId).", 400)
    try:
        revision_id = safe_int(raw_rev_id, minimum=1, maximum=2_147_483_647)
    except ValueError:
        return _error("Mã phiên bản (revisionId) không hợp lệ.", 400)

    snapshot_side = str(body.get("snapshotSide") or body.get("snapshot_side") or "before").strip().lower()
    note = clean_text(body.get("note") or body.get("editorNote") or "", maximum=1000)
    try:
        detail = editorial_service.rollback_editorial_revision(
            recipe_id,
            revision_id,
            user["id"],
            snapshot_side=snapshot_side,
            note=note,
        )
        return jsonify({"success": True, "detail": detail})
    except LookupError as exc:
        return _error(str(exc), 404)
    except editorial_service.EditorialConflictError as exc:
        return _error(str(exc), 409)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.get("/recipes/<int:recipe_id>/comments")
def recipe_comments(recipe_id: int):
    user = current_user()
    recipe = repo.get_recipe(recipe_id)
    if not recipe:
        priv = repo.get_recipe(recipe_id, include_private=True)
        is_admin = bool(user and user.get("role") == "admin")
        is_author = bool(
            user
            and priv
            and priv.get("authorId") is not None
            and int(priv["authorId"]) == int(user["id"])
        )
        if not priv or (not is_admin and not is_author):
            return _error("Không tìm thấy công thức công khai.", 404)
    rows = comment_repo.list_public_recipe_comments(recipe_id)
    payload: dict[str, Any] = {"comments": rows, "total": len(rows)}
    if user:
        payload["myComments"] = comment_repo.list_user_comments(user["id"], recipe_id=recipe_id)
    return jsonify(payload)


def _extract_raw_comment_text(body: dict[str, Any]) -> str:
    raw = body.get("comment") if "comment" in body else body.get("content")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise CommentValidationError("Nội dung bình luận không hợp lệ.")
    return raw


@api.post("/recipes/<int:recipe_id>/comments")
@login_required
def add_recipe_comment(recipe_id: int):
    body = _body()
    tamper = has_tamper_fields(body)
    if tamper:
        return _error(
            f"Không được phép gửi trường kiểm duyệt từ phía client: {', '.join(tamper)}.",
            400,
        )

    recipe = repo.get_recipe(recipe_id)
    if not recipe:
        return _error("Không tìm thấy công thức công khai.", 404)

    user = current_user()
    try:
        raw_text = _extract_raw_comment_text(body)
        norm_preview = normalize_comment_text(raw_text)
        content_hash = str(norm_preview.get("content_hash") or "")
        recent_count, secs_ago = comment_repo.count_recent_user_comments(user["id"])
        dup_window = int(current_app.config.get("COMMENT_DUPLICATE_WINDOW_SECONDS", 300))
        dup_count = comment_repo.find_recent_duplicate_comment(
            user["id"],
            recipe_id,
            content_hash,
            window_seconds=dup_window,
        )
        cross_dup_count = comment_repo.count_cross_recipe_duplicates(
            user["id"],
            recipe_id,
            content_hash,
        )
        prev_rejected_count = comment_repo.count_previously_rejected_duplicates(
            user["id"],
            content_hash,
        )
        mod_res = moderate_comment_submission(
            raw_text,
            user_id=user["id"],
            recipe_id=recipe_id,
            recipe_title=str(recipe.get("title") or ""),
            is_edit=False,
            duplicate_count=dup_count,
            cross_recipe_duplicate_count=cross_dup_count,
            previously_rejected_count=prev_rejected_count,
            recent_post_count=recent_count,
            seconds_since_last_post=secs_ago,
            enforce_rate_limit=True,
        )
        item = comment_repo.create_moderated_comment(recipe_id, user, mod_res)
        return (
            jsonify(
                {
                    "success": True,
                    "comment": item,
                    "moderationStatus": mod_res["status"],
                    "message": mod_res["user_status_message"],
                }
            ),
            201,
        )
    except CommentRateLimitError as exc:
        resp = jsonify(
            {
                "success": False,
                "error": str(exc),
                "retryAfter": exc.retry_after_seconds,
            }
        )
        resp.status_code = 429
        resp.headers["Retry-After"] = str(exc.retry_after_seconds)
        return resp
    except LookupError as exc:
        return _error(str(exc), 404)
    except (CommentValidationError, ValueError) as exc:
        return _error(str(exc), 400)


def _handle_edit_comment(comment_id: int, expected_recipe_id: int | None = None):
    body = _body()
    tamper = has_tamper_fields(body)
    if tamper:
        return _error(
            f"Không được phép gửi trường kiểm duyệt từ phía client: {', '.join(tamper)}.",
            400,
        )

    existing = comment_repo.get_comment_by_id(comment_id)
    if not existing:
        return _error("Không tìm thấy bình luận.", 404)
    if expected_recipe_id is not None and int(existing["recipe_id"]) != int(expected_recipe_id):
        return _error("Không tìm thấy bình luận.", 404)

    recipe_id = int(existing["recipe_id"])
    recipe = repo.get_recipe(recipe_id)
    if not recipe:
        return _error("Không tìm thấy công thức công khai.", 404)

    user = current_user()
    if int(existing["user_id"]) != int(user["id"]):
        return _error("Bạn chỉ được chỉnh sửa bình luận của chính mình.", 403)

    curr_status = str(existing.get("status") or "PENDING_REVIEW").upper()
    if curr_status not in EDITABLE_USER_STATUSES:
        return _error("Bình luận ở trạng thái hiện tại không thể chỉnh sửa.", 409)

    try:
        raw_text = _extract_raw_comment_text(body)
        norm_preview = normalize_comment_text(raw_text)
        content_hash = str(norm_preview.get("content_hash") or "")
        recent_count, secs_ago = comment_repo.count_recent_user_comments(user["id"])
        dup_window = int(current_app.config.get("COMMENT_DUPLICATE_WINDOW_SECONDS", 300))
        dup_count = comment_repo.find_recent_duplicate_comment(
            user["id"],
            recipe_id,
            content_hash,
            window_seconds=dup_window,
            exclude_comment_id=comment_id,
        )
        cross_dup_count = comment_repo.count_cross_recipe_duplicates(
            user["id"],
            recipe_id,
            content_hash,
            exclude_comment_id=comment_id,
        )
        prev_rejected_count = comment_repo.count_previously_rejected_duplicates(
            user["id"],
            content_hash,
            exclude_comment_id=comment_id,
        )
        mod_res = moderate_comment_submission(
            raw_text,
            user_id=user["id"],
            recipe_id=recipe_id,
            recipe_title=str(recipe.get("title") or ""),
            is_edit=True,
            duplicate_count=dup_count,
            cross_recipe_duplicate_count=cross_dup_count,
            previously_rejected_count=prev_rejected_count,
            recent_post_count=recent_count,
            seconds_since_last_post=secs_ago,
            enforce_rate_limit=True,
        )
        updated = comment_repo.update_edited_comment(comment_id, user["id"], mod_res)
        return jsonify(
            {
                "success": True,
                "comment": updated,
                "moderationStatus": mod_res["status"],
                "message": mod_res["user_status_message"],
            }
        )
    except CommentRateLimitError as exc:
        resp = jsonify(
            {
                "success": False,
                "error": str(exc),
                "retryAfter": exc.retry_after_seconds,
            }
        )
        resp.status_code = 429
        resp.headers["Retry-After"] = str(exc.retry_after_seconds)
        return resp
    except LookupError as exc:
        return _error(str(exc), 404)
    except PermissionError as exc:
        return _error(str(exc), 403)
    except CommentStateTransitionError as exc:
        return _error(str(exc), 409)
    except (CommentValidationError, ValueError) as exc:
        return _error(str(exc), 400)


@api.put("/recipes/<int:recipe_id>/comments/<int:comment_id>")
@login_required
def edit_recipe_comment(recipe_id: int, comment_id: int):
    return _handle_edit_comment(comment_id, expected_recipe_id=recipe_id)


@api.put("/comments/<int:comment_id>")
@login_required
def edit_comment(comment_id: int):
    return _handle_edit_comment(comment_id, expected_recipe_id=None)


@api.get("/comments/my")
@login_required
def my_comments():
    items = comment_repo.list_user_comments(current_user()["id"])
    return jsonify({"success": True, "comments": items, "total": len(items)})


@api.get("/comments")
@admin_required
def comments():
    rows = repo.list_comments(approved_only=False)
    return jsonify({"comments": rows, "total": len(rows)})


@api.delete("/comments/<int:comment_id>")
@login_required
def delete_comment(comment_id: int):
    user = current_user()
    try:
        deleted = repo.delete_comment(comment_id, user["id"], admin=user["role"] == "admin")
        return jsonify({"success": True, "deletedId": comment_id}) if deleted else _error("Không tìm thấy bình luận.", 404)
    except PermissionError as exc:
        return _error(str(exc), 403)


@api.get("/admin/comments/stats")
@admin_required
def admin_comments_stats():
    return jsonify(comment_repo.get_admin_comment_stats())


@api.get("/admin/comments")
@admin_required
def admin_comments_list():
    try:
        page = safe_int(request.args.get("page", 1), minimum=1, maximum=10000, default=1)
        limit = safe_int(request.args.get("limit", 20), minimum=1, maximum=100, default=20)
        raw_uid = request.args.get("user_id") or request.args.get("userId")
        raw_rid = request.args.get("recipe_id") or request.args.get("recipeId")
        user_id = safe_int(raw_uid, minimum=1, maximum=2_147_483_647) if raw_uid not in (None, "") else None
        recipe_id = safe_int(raw_rid, minimum=1, maximum=2_147_483_647) if raw_rid not in (None, "") else None
        data = comment_repo.list_admin_comments(
            status=str(request.args.get("status") or "all"),
            category=str(request.args.get("category") or "all"),
            severity=str(request.args.get("severity") or "all"),
            ai_decision=str(request.args.get("ai_decision") or request.args.get("aiDecision") or "all"),
            user_id=user_id,
            recipe_id=recipe_id,
            q=str(request.args.get("q") or ""),
            date_from=str(request.args.get("date_from") or request.args.get("dateFrom") or ""),
            date_to=str(request.args.get("date_to") or request.args.get("dateTo") or ""),
            page=page,
            limit=limit,
        )
        return jsonify(data)
    except ValueError as exc:
        return _error(str(exc), 400)


@api.get("/admin/comments/<int:comment_id>")
@admin_required
def admin_comment_detail(comment_id: int):
    detail = comment_repo.get_admin_comment_detail(comment_id)
    return jsonify(detail) if detail else _error("Không tìm thấy bình luận.", 404)


@api.get("/admin/comments/<int:comment_id>/history")
@admin_required
def admin_comment_history(comment_id: int):
    existing = comment_repo.get_comment_by_id(comment_id)
    history = comment_repo.get_comment_moderation_history(comment_id)
    if not existing and not history:
        return _error("Không tìm thấy bình luận.", 404)
    return jsonify({"success": True, "commentId": comment_id, "history": history, "total": len(history)})


def _handle_admin_comment_action(comment_id: int, action: str):
    body = _body()
    reason = str(body.get("reason") or body.get("note") or body.get("moderationNote") or "")
    try:
        detail = comment_repo.apply_admin_action(comment_id, action, current_user(), reason=reason)
        return jsonify({"success": True, "comment": detail, "stats": comment_repo.get_admin_comment_stats()})
    except LookupError as exc:
        return _error(str(exc), 404)
    except CommentStateTransitionError as exc:
        msg = str(exc)
        status_code = 409 if any(k in msg for k in ("đã ở trạng thái", "không thể chuyển", "Không thể khôi phục")) else 400
        return _error(msg, status_code)


@api.post("/admin/comments/<int:comment_id>/approve")
@admin_required
def admin_approve_comment(comment_id: int):
    return _handle_admin_comment_action(comment_id, "approve")


@api.post("/admin/comments/<int:comment_id>/reject")
@admin_required
def admin_reject_comment(comment_id: int):
    return _handle_admin_comment_action(comment_id, "reject")


@api.post("/admin/comments/<int:comment_id>/request-edit")
@admin_required
def admin_request_edit_comment(comment_id: int):
    return _handle_admin_comment_action(comment_id, "request_edit")


@api.post("/admin/comments/<int:comment_id>/hide")
@admin_required
def admin_hide_comment(comment_id: int):
    return _handle_admin_comment_action(comment_id, "hide")


@api.post("/admin/comments/<int:comment_id>/restore")
@admin_required
def admin_restore_comment(comment_id: int):
    return _handle_admin_comment_action(comment_id, "restore")


@api.post("/admin/comments/bulk-action")
@admin_required
def admin_bulk_comment_action():
    body = _body()
    raw_ids = body.get("commentIds") if "commentIds" in body else body.get("comment_ids")
    if not isinstance(raw_ids, list):
        return _error("commentIds phải là một danh sách.", 400)
    action = str(body.get("action") or "")
    reason = str(body.get("reason") or body.get("note") or "")
    try:
        result = comment_repo.apply_bulk_admin_action(raw_ids, action, current_user(), reason=reason)
        return jsonify({"success": True, **result})
    except LookupError as exc:
        return _error(str(exc), 404)
    except CommentStateTransitionError as exc:
        return _error(str(exc), 400)


@api.get("/admin/users/<int:user_id>")
@admin_required
def admin_user_detail(user_id: int):
    summary = comment_repo.get_admin_user_summary(user_id)
    return jsonify({"success": True, "user": summary}) if summary else _error("Không tìm thấy tài khoản.", 404)


@api.post("/nutrition/estimate")
def nutrition_estimate():
    body = _body()
    items = body.get("ingredients") or []
    if not isinstance(items, list):
        return _error("ingredients must be a list.", 400)
    raw_servings = body.get("servings")
    if raw_servings is None or str(raw_servings).strip() == "":
        servings = 2
    else:
        try:
            servings = safe_int(raw_servings, minimum=1, maximum=50)
        except ValueError as exc:
            return _error(str(exc), 400)

    raw_ings, raw_syns = nutrition_repo._load_all_ingredients_and_synonyms()
    formatted_all = [format_ingredient_record(r) for r in raw_ings]
    by_id = {int(item["id"]): item for item in formatted_all}
    syn_map = build_synonym_map(raw_syns)

    resolved_rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("ingredient_name") or "").strip()
        raw_iid = item.get("ingredientId") if "ingredientId" in item else item.get("ingredient_id")
        matched: dict[str, Any] | None = None
        if raw_iid is not None and str(raw_iid).strip() != "":
            try:
                iid = int(raw_iid)
                if iid > 0:
                    matched = by_id.get(iid)
            except (TypeError, ValueError):
                matched = None
        if matched is None and name:
            matched = find_exact_or_alias_match(name, formatted_all, synonyms=syn_map)

        row_payload: dict[str, Any] = {
            "name": name or (matched["name"] if matched else ""),
            "amount": item.get("amount"),
            "quantity": item.get("quantity"),
            "unit": item.get("unit"),
        }
        if matched:
            row_payload.update({
                "ingredientId": matched["id"],
                "baseUnit": matched["baseUnit"],
                "nutritionStatus": matched["nutritionStatus"],
                "per100": {
                    field: matched.get(field)
                    for field in NUTRIENT_FIELDS
                },
            })
        else:
            row_payload["ingredientId"] = None
        resolved_rows.append(row_payload)

    calc = calculate_recipe_nutrition(resolved_rows, servings=servings)
    return jsonify({
        "success": True,
        "servings": calc["servings"],
        "nutrition": calc["perServing"],
        "totals": calc["totals"],
        "perServing": calc["perServing"],
        "partialTotals": calc["partialTotals"],
        "partialPerServing": calc["partialPerServing"],
        "nutritionStatus": calc["nutritionStatus"],
        "missingFields": calc["missingFields"],
        "insufficientFields": calc["insufficientFields"],
        "unsupportedUnits": calc["unsupportedUnits"],
        "unlinkedIngredients": calc["unlinkedIngredients"],
        "unverifiedIngredients": calc["unverifiedIngredients"],
        "failedIngredients": calc["failedIngredients"],
        "rows": calc["rows"],
        "basis": "deterministic calculation per serving using ingredient values per 100g/100ml",
    })


@api.post("/chatbot/sessions")
def create_chat_session():
    user=current_user(); body=_body(); recipe_id=body.get("recipe_id") or body.get("recipeId")
    if recipe_id:
        recipe=repo.get_recipe(int(recipe_id))
        if not recipe: return _error("Không tìm thấy công thức công khai.",404)
        recipe_id=recipe["id"]
    session_id=secrets.token_urlsafe(32)
    repo.create_chat_session(session_id,user["id"] if user else None,recipe_id)
    guest_ids=session.get("guest_chat_sessions",[])
    if not user:
        guest_ids.append(session_id); session["guest_chat_sessions"]=guest_ids[-20:]
    return jsonify({"success":True,"session_id":session_id}),201


def _owned_chat_session(session_id: str):
    row=repo.get_chat_session(session_id)
    if not row: return None
    user=current_user()
    if row["user_id"] is not None:
        return row if user and user["id"]==row["user_id"] else None
    return row if session_id in session.get("guest_chat_sessions",[]) else None


@api.get("/chatbot/sessions/<session_id>")
def get_chat_session(session_id: str):
    if not _owned_chat_session(session_id): return _error("Không tìm thấy phiên trò chuyện.",404)
    return jsonify({"session_id":session_id,"messages":repo.get_chat_history(session_id)})


@api.delete("/chatbot/sessions/<session_id>")
def delete_chat_session(session_id: str):
    if not _owned_chat_session(session_id): return _error("Không tìm thấy phiên trò chuyện.",404)
    repo.delete_chat_session(session_id)
    guest_ids=[item for item in session.get("guest_chat_sessions",[]) if item!=session_id]
    session["guest_chat_sessions"]=guest_ids
    return jsonify({"success":True})


@api.post("/chatbot")
def chatbot():
    body=_body()
    if "apiKey" in body or "api_key" in body:
        return _error("API key is server-managed and cannot be sent by clients.",400)
    message=str(body.get("message") or "")
    session_id=str(body.get("session_id") or body.get("sessionId") or "")
    if not session_id or not _owned_chat_session(session_id):
        return _error("Phiên trò chuyện không hợp lệ. Hãy bắt đầu cuộc trò chuyện mới.",404)
    chat=repo.get_chat_session(session_id)
    recipe_id=body.get("recipe_id") or body.get("recipeId") or chat.get("context_recipe_id")
    history=repo.get_chat_history(session_id)
    user=current_user()
    result=answer_message(
        message,
        recipe_id=int(recipe_id) if recipe_id else None,
        history=history,
        clarified=bool(body.get("clarified")),
        viewer_user_id=user["id"] if user else None,
        is_admin=bool(user and user.get("role")=="admin"),
    )
    if result["classification"] not in ("EMPTY","TOO_LONG"):
        repo.save_chat_messages(session_id,message,result["reply"])
    status_by_error={
        "AI_CONFIGURATION_ERROR":503,
        "AI_MISSING_API_KEY":503,
        "AI_INVALID_API_KEY":503,
        "AI_EXPIRED_REVOKED_API_KEY":503,
        "AI_PERMISSION_DENIED":503,
        "AI_SERVICE_UNAVAILABLE":503,
        "AI_INVALID_INPUT":400,
        "AI_REQUEST_REJECTED":400,
    }
    return jsonify({"success":True,**result}),status_by_error.get(result.get("error_code"),200)


@api.post("/chatbot/feedback")
def chatbot_feedback():
    body=_body()
    session_id=str(body.get("session_id") or body.get("sessionId") or "").strip()
    if session_id and not _owned_chat_session(session_id):
        return _error("Phiên trò chuyện không hợp lệ.",404)
    try:
        qa_id=safe_int(body.get("qa_id") or body.get("qaId"),minimum=1,maximum=10**9)
        rating=int(body.get("rating") or 0)
        if rating not in (1,-1):
            raise ValueError("rating must be 1 or -1.")
    except (TypeError,ValueError) as exc:
        return _error(str(exc),400)
    updated=repo.record_chatbot_feedback(qa_id,rating)
    if not updated:
        return _error("Không tìm thấy mục kiến thức trợ lý để đánh giá.",404)
    return jsonify({"success":True,"feedback":updated})


@api.get("/chatbot/config")
def chatbot_config():
    from backend.bansos_client import get_bansos_runtime_status
    from backend.config import validate_gemini_configuration

    validation = validate_gemini_configuration()
    bansos_status = get_bansos_runtime_status()
    primary_configured = bool(bansos_status.get("configured"))
    fallback_configured = bool(validation["configured"])
    return jsonify({
        "success": True,
        "configured": bool(primary_configured or fallback_configured),
        "primaryConfigured": primary_configured,
        "primaryProvider": "bansos",
        "primaryModel": bansos_status.get("model", ""),
        "baseUrl": bansos_status.get("base_url", ""),
        "fallbackConfigured": fallback_configured,
        "inputKeyEnabled": False,
        "apiKeyStatus": validation["api_key_status"],
        "apiKeyValidity": validation["api_key_validity"],
        "keyConflict": validation["api_key_conflict"],
        "errors": list(validation["errors"]),
    })

