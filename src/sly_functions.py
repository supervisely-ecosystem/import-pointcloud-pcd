import os
from pathlib import Path

import supervisely as sly
from supervisely.api.module_api import ApiField
from supervisely.app.widgets import SlyTqdm
from supervisely.imaging.image import SUPPORTED_IMG_EXTS
from supervisely.io.fs import get_file_ext, get_file_name, get_file_name_with_ext
from supervisely.io.json import load_json_file

import src.download_progress as download_progress
import src.sly_globals as g

# Files found in the input that will not be imported (unsupported, or images/json that are
# not a related image of any point cloud). Kept here rather than in sly_globals because
# main.py and this module import sly_globals under two different module names.
# The source is only removed from Team Files when this stays empty.
SKIPPED_FILES = []


def get_project_name_from_input_path(input_path: str) -> str:
    """Returns project name from target sly folder name."""
    if len(g.PROJECT_NAME) > 0:
        return g.PROJECT_NAME
    return os.path.basename(os.path.normpath(input_path))


def get_items_in_dataset(names: list, paths: list) -> tuple:
    """Get .pcd files."""
    res_batch_names = []
    res_batch_paths = []
    for name, path in zip(names, paths):
        try:
            file_ext = get_file_ext(path).lower()
            if file_ext == ".pcd":
                res_batch_names.append(name)
                res_batch_paths.append(path)
        except Exception as e:
            sly.logger.warning(
                "Skip image {!r}: {}".format(name, str(e)), extra={"file_path": path}
            )
    return res_batch_names, res_batch_paths


def download_project(api: sly.Api, input_path: str) -> str:
    """Download target directory with pcd files."""
    if g.IS_ON_AGENT:
        agent_id, cur_files_path = api.file.parse_agent_id_and_path(input_path)
    else:
        cur_files_path = input_path

    sizeb = api.file.get_directory_size(g.TEAM_ID, input_path)
    extract_dir = os.path.join(g.STORAGE_DIR, cur_files_path.strip("/"))
    progress_cb = download_progress.get_progress_cb(
        api, g.TASK_ID, f"Downloading {input_path.strip('/')}", sizeb, is_size=True
    )
    api.file.download_directory(g.TEAM_ID, input_path, extract_dir, progress_cb)


def get_related_image_and_meta_paths(local_path_to_pcd_file: str, pcd_file_name: str) -> tuple:
    """Get related image and image meta paths from dataset directory if they exist."""
    ds_root_dir = os.path.dirname(local_path_to_pcd_file)
    if not sly.fs.dir_exists(ds_root_dir):
        return None, None
    rel_images_dir_name = (
        f"{get_file_name(pcd_file_name)}{get_file_ext(pcd_file_name).replace('.', '_')}"
    )
    rel_images_dir = os.path.join(ds_root_dir, "related_images", rel_images_dir_name)
    rel_image_path = None
    rel_image_meta_path = None
    if not os.path.exists(rel_images_dir):
        return None, None
    files_in_dir = os.listdir(rel_images_dir)
    for file in files_in_dir:
        if file.startswith(f"{get_file_name(pcd_file_name)}."):
            file_ext = get_file_ext(file).lower()
            if file_ext in SUPPORTED_IMG_EXTS:
                rel_image_path = os.path.join(rel_images_dir, file)
                rel_image_meta_path = os.path.join(rel_images_dir, f"{file}.json")
                if sly.fs.file_exists(rel_image_path) and sly.fs.file_exists(rel_image_meta_path):
                    break
                else:
                    return None, None
    return rel_image_path, rel_image_meta_path


def get_datasets_items_map(dir_info: list, storage_dir) -> tuple:
    """Creates a dictionary map based on api response from the target sly folder data."""
    datasets_images_map = {}
    other_files = []  # images / json: imported only as related images of a point cloud
    for file_info in dir_info:
        remote_file_path = file_info["path"]
        if g.IS_ON_AGENT:
            agent_id, remote_file_path = g.api.file.parse_agent_id_and_path(remote_file_path)
        full_path_file = f"{storage_dir}{remote_file_path}"
        file_ext = get_file_ext(full_path_file).lower()  # .Pcd / .PCD / .JPG are valid too
        if file_ext not in g.ALLOWED_POINTCLOUD_EXTENSIONS:
            if file_ext not in SUPPORTED_IMG_EXTS and file_ext != ".json":
                sly.logger.warn(
                    f"File skipped '{full_path_file}': {file_ext} is not supported. "
                    f"Supported extensions: {g.ALLOWED_POINTCLOUD_EXTENSIONS}."
                )
                SKIPPED_FILES.append(remote_file_path)
            else:
                other_files.append((full_path_file, remote_file_path))
            continue

        file_name = get_file_name_with_ext(full_path_file)
        file_hash = file_info["hash"]
        file_related_image_path, file_related_image_meta_path = get_related_image_and_meta_paths(
            full_path_file, file_name
        )
        try:
            ds_name = get_dataset_name(remote_file_path.lstrip("/"))
        except:
            ds_name = g.DEFAULT_DATASET_NAME
        if ds_name not in datasets_images_map.keys():
            datasets_images_map[ds_name] = {
                "pcd_names": [],
                "pcd_paths": [],
                "pcd_hashes": [],
                "pcd_related_images": {"images_paths": [], "images_metas_paths": []},
            }

        if file_name in datasets_images_map[ds_name]["pcd_names"]:
            temp_name = sly.fs.get_file_name(full_path_file)
            temp_ext = sly.fs.get_file_ext(full_path_file)
            new_file_name = f"{temp_name}_{sly.rand_str(5)}{temp_ext}"
            sly.logger.warning(
                "Name {!r} already exists in dataset {!r}: renamed to {!r}".format(
                    file_name, ds_name, new_file_name
                )
            )
            file_name = new_file_name

        datasets_images_map[ds_name]["pcd_names"].append(file_name)
        datasets_images_map[ds_name]["pcd_paths"].append(full_path_file)
        datasets_images_map[ds_name]["pcd_hashes"].append(file_hash)
        datasets_images_map[ds_name]["pcd_related_images"]["images_paths"].append(
            file_related_image_path
        )
        datasets_images_map[ds_name]["pcd_related_images"]["images_metas_paths"].append(
            file_related_image_meta_path
        )

    related_files = set()
    for ds in datasets_images_map.values():
        for key in ("images_paths", "images_metas_paths"):
            related_files.update(
                os.path.normpath(p) for p in ds["pcd_related_images"][key] if p is not None
            )
    for full_path_file, remote_file_path in other_files:
        if os.path.normpath(full_path_file) not in related_files:
            sly.logger.warn(
                f"File skipped '{full_path_file}': it is not a related image (or its meta) "
                "of any point cloud."
            )
            SKIPPED_FILES.append(remote_file_path)

    datasets_names = list(datasets_images_map.keys())
    return datasets_names, datasets_images_map


def upload_pointclouds(
    api: sly.Api,
    dataset_id: int,
    dataset_name: str,
    progress_bar: SlyTqdm,
    pcd_names: list,
    pcd_paths: list,
) -> list:
    """Get pcd files and upload to project."""
    all_pointclouds_infos = []
    batch_size = 10 if len(pcd_names) >= 10 else len(pcd_names)
    for batch_names, batch_paths in progress_bar(
        zip(
            sly.batched(seq=pcd_names, batch_size=batch_size),
            sly.batched(seq=pcd_paths, batch_size=batch_size),
        ),
        total=len(pcd_paths) // batch_size,
        message="Dataset: {!r} pointclouds".format(dataset_name),
    ):
        res_batch_names, res_batch_paths = get_items_in_dataset(
            names=batch_names, paths=batch_paths
        )
        pointclouds_infos = api.pointcloud.upload_paths(
            dataset_id=dataset_id, names=res_batch_names, paths=res_batch_paths
        )
        all_pointclouds_infos.extend(pointclouds_infos)
    return all_pointclouds_infos


def get_related_image_name(rimg_path: str, pcd_path: str, pcd_name: str) -> str:
    """Name of a related image in the dataset: its own file name.

    Names are unique across the dataset (point clouds and related images alike), so the image
    must not take its point cloud's name. If the point cloud was renamed on upload (duplicate
    name), the image's leading point cloud name is renamed the same way.
    """
    img_name = os.path.basename(rimg_path)
    src_stem = get_file_name(pcd_path)
    dst_stem = get_file_name(pcd_name)
    if src_stem != dst_stem and img_name.startswith(f"{src_stem}."):
        img_name = f"{dst_stem}{img_name[len(src_stem):]}"
    return img_name


def get_related_image_meta(meta_path: str) -> dict:
    """Camera meta (deviceId, sensorsData, ...) from the related image's json file.

    Accepts the Supervisely format ({"name": ..., "meta": {...}}) and a bare meta dict.
    """
    meta_json = load_json_file(meta_path)
    if isinstance(meta_json.get(ApiField.META), dict):
        return meta_json[ApiField.META]
    return meta_json


def upload_related_images(
    api: sly.Api,
    dataset_name: str,
    progress_bar: SlyTqdm,
    pointclouds_infos: list,
    pcd_paths: list,
    pcd_rel_images_paths: list,
    pcd_rel_images_meta_paths: list,
) -> None:
    """Upload related images to corresponding pointclouds in project."""
    items = [
        (pcd_info, pcd_path, rimg_path, meta_path)
        for pcd_info, pcd_path, rimg_path, meta_path in zip(
            pointclouds_infos, pcd_paths, pcd_rel_images_paths, pcd_rel_images_meta_paths
        )
        if rimg_path is not None and meta_path is not None
    ]
    if len(items) == 0:
        return

    batch_size = 10
    for batch in progress_bar(
        sly.batched(seq=items, batch_size=batch_size),
        total=(len(items) + batch_size - 1) // batch_size,
        message="Dataset: {!r} related images".format(dataset_name),
    ):
        images_infos = []
        for pcd_info, pcd_path, rimg_path, meta_path in batch:
            img_hash = api.pointcloud.upload_related_image(rimg_path)
            if isinstance(img_hash, list):
                img_hash = img_hash[0]

            image_info = {
                ApiField.ENTITY_ID: pcd_info.id,
                ApiField.NAME: get_related_image_name(rimg_path, pcd_path, pcd_info.name),
                ApiField.HASH: img_hash,
                ApiField.META: get_related_image_meta(meta_path),
            }
            images_infos.append(image_info)

        api.pointcloud.add_related_images(images_infos)


def shutdown_app():
    try:
        sly.app.fastapi.shutdown()
    except KeyboardInterrupt:
        sly.logger.info("Application shutdown successfully")


def get_dataset_name(file_path: str, default: str = "ds0") -> str:
    """Dataset name from image path."""
    dir_path = os.path.split(file_path)[0]
    ds_name = default
    path_parts = Path(dir_path).parts
    if len(path_parts) != 1:
        if g.INPUT_PATH.startswith("/import/import-pointclouds-pcd/"):
            if len(path_parts) > 4:
                ds_name = path_parts[4]
        else:
            ds_name = path_parts[-1]
    return ds_name


def is_archive(path):
    return get_file_ext(path) in [".zip", ".tar"] or path.endswith(".tar.gz")
