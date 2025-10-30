#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Set

from loguru import logger


@dataclass
class CmdOptions:
    host: str
    guest: str
    out: str


class NVvGPUDriverHybridizer:
    """
    Hybridize NVIDIA vGPU Host and Guest drivers to retain the Host's CUDA capability.

    Because NVIDIA's official vGPU KVM Host driver do not include CUDA and its required binary libraries,
    the Host cannot use CUDA — CUDA is only available inside VMs with the Guest driver installed.

    In special cases, to retain CUDA capability on both the Host and the Guest,
    the two drivers can be "hybridized".
    Starting from the Guest driver, add, replace, or patch the necessary source code, scripts,
    and binary library files from the original Host driver to turn it into a Host driver
    that provides CUDA capability.

    Note 1: In newer drivers the final (patch) version numbers may differ between Host and Guest,
    which can cause conflicts in some modules and driver versions. We need to patch the
    version strings embedded in the binaries of those modules so they match the driver version.

    Note 2: Only perform hybridization on Host and Guest drivers of the same release;
    hybridizing mismatched versions may lead to unknown consequences.
    For example:

    | vGPU Version | Host Driver Version | Guest Driver Version | Is Verified |
    | :----------: | :-----------------: | :------------------: | :---------: |
    | 19.0 | 580.65.05 | 580.65.06 | ✅️ |
    | 19.1 | 580.82.02 | 580.82.07 | ❓ |
    | 19.2 | 580.95.02 | 580.95.05 | ❓ |
    """

    def __init__(
        self,
        host_extracted_root: str | Path,
        guest_extracted_root: str | Path,
        out_root: str | Path,
        clean_out_root: bool = True,
    ):
        """
        Initialize

        :param host_extracted_root: path to extracted Host driver
        :param guest_extracted_root: path to extracted Guest driver
        :param out_root: path to output directory
        :param clean_out_root: clean output directory before copying files, defaults to True
        """
        self.host_root = Path(host_extracted_root)
        self.guest_root = Path(guest_extracted_root)
        self.out_root = Path(out_root)
        self._init()

    @classmethod
    def read_version_from_manifest(cls, root_path: Path):
        manifest_path = root_path / ".manifest"
        return manifest_path.read_text().splitlines()[1].strip()

    def _init(self):
        self.host_version = self.read_version_from_manifest(self.host_root)
        self.guest_version = self.read_version_from_manifest(self.guest_root)
        logger.info(f"Host version: {self.host_version}")
        logger.info(f"Guest version: {self.guest_version}")
        self.out_root.mkdir(parents=True, exist_ok=True)

    def copy_all(self, src: Path, dst: Path, copy_map: List[str]):
        for item in copy_map:
            src_path = src / item
            dst_path = dst / item
            if src_path.is_dir():
                shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
            else:
                original_mode = None
                if dst_path.exists() and not os.access(dst_path, os.W_OK):
                    original_mode = os.stat(dst_path).st_mode
                    os.chmod(dst_path, 0o777)
                shutil.copy(src_path, dst_path)
                if original_mode is not None:
                    os.chmod(dst_path, original_mode)
            logger.debug(f"Copied: {src_path.as_posix()} -> {dst_path.as_posix()}")

    def write_file(self, dst: Path, content: str | bytes):
        original_mode = None
        if dst.exists() and not os.access(dst, os.W_OK):
            original_mode = os.stat(dst).st_mode
            os.chmod(dst, 0o777)
        if isinstance(content, str):
            dst.write_text(content)
        else:
            dst.write_bytes(content)
        if original_mode is not None:
            os.chmod(dst, original_mode)

    def replace_firmware(self):
        logger.info(f"Replacing firmware...")
        shutil.rmtree(self.out_root / "firmware")
        shutil.copytree(self.host_root / "firmware", self.out_root / "firmware")
        logger.info(f"Finished replacing firmware")

    def merge_install_script(self, script_name: str):
        host_path = self.host_root / "init-scripts" / script_name
        guest_path = self.guest_root / "init-scripts" / script_name
        out_path = self.out_root / "init-scripts" / script_name

        host_script = host_path.read_text()
        host_st_idx = host_script.find("IS_VGX") - 1
        host_ed_idx = host_script.rfind("fi") + 3
        host_script = host_script[host_st_idx:host_ed_idx]

        guest_script = guest_path.read_text()
        guest_last_fi = guest_script.rfind("fi") + 3
        guest_script = (
            guest_script[:guest_last_fi] + host_script + guest_script[guest_last_fi:]
        )
        self.write_file(out_path, guest_script)
        logger.info(f"Merged: init-scripts/{script_name}")

    def merge_init_scripts(self):
        logger.info(f"Merging init-scripts...")
        copy_map = ["systemd", "sysv", "upstart", "pre-unload"]
        self.copy_all(
            self.host_root / "init-scripts", self.out_root / "init-scripts", copy_map
        )
        self.merge_install_script("post-install")
        self.merge_install_script("pre-uninstall")
        logger.info(f"Finished merging init-scripts")

    def update_conftest_sh(self, kernel_name: str):
        guest_path = self.guest_root / f"{kernel_name}/conftest.sh"
        out_path = self.out_root / f"{kernel_name}/conftest.sh"

        guest_script = guest_path.read_text()
        guest_script = guest_script.replace(
            "# GRID_BUILD parameter", "VGX_KVM_BUILD=1\n# GRID_BUILD parameter"
        )
        self.write_file(out_path, guest_script)
        logger.info(f"Updated: {kernel_name}/conftest.sh")

    def update_nvidia_sources_kbuild(self, kernel_name: str):
        guest_path = self.guest_root / f"{kernel_name}/nvidia/nvidia-sources.Kbuild"
        out_path = self.out_root / f"{kernel_name}/nvidia/nvidia-sources.Kbuild"

        guest_script = guest_path.read_text()
        guest_script = guest_script.replace(
            "NVIDIA_SOURCES += nvidia/libspdm_rsa_ext.c",
            "NVIDIA_SOURCES += nvidia/libspdm_rsa_ext.c\nNVIDIA_SOURCES += nvidia/nv-vgpu-vfio-interface.c",
        )
        self.write_file(out_path, guest_script)
        logger.info(f"Updated: {kernel_name}/nvidia/nvidia-sources.Kbuild")

    def patch_binary_ver_from_host_to_guest(self, src: Path, dst: Path):
        binary_content = src.read_bytes()
        occurrences = binary_content.count(self.host_version.encode())
        binary_content = binary_content.replace(
            self.host_version.encode(), self.guest_version.encode()
        )
        self.write_file(dst, binary_content)
        logger.info(
            f"Patched: {dst.relative_to(self.out_root).as_posix()} ({occurrences} occurrences)"
        )

    def merge_kernel(self, is_open: bool = False):
        kernel_name = "kernel" + ("-open" if is_open else "")
        logger.info(f"Merging {kernel_name}...")
        copy_map = [
            "common/inc/nv-vgpu-vfio-interface.h",
            "nvidia/nv-vgpu-vfio-interface.c",
            # "nvidia/nv-kernel.o_binary",
            "nvidia-vgpu-vfio",
        ]
        self.copy_all(
            self.host_root / kernel_name, self.out_root / kernel_name, copy_map
        )
        self.patch_binary_ver_from_host_to_guest(
            self.host_root / kernel_name / "nvidia/nv-kernel.o_binary",
            self.out_root / kernel_name / "nvidia/nv-kernel.o_binary",
        )
        self.update_conftest_sh(kernel_name)
        self.update_nvidia_sources_kbuild(kernel_name)
        logger.info(f"Finished merging {kernel_name}")

    def merge_files(self):
        logger.info(f"Merging files...")
        copy_map = [
            "GRID_LICENSE",
            "grid-third-party-licenses.txt",
            "is_vgpu_host_package.txt",
            # f"libnvidia-vgpu.so.{self.host_version}",
            # f"libnvidia-vgxcfg.so.{self.host_version}",
            # "nvidia-vgpud",
            # "nvidia-vgpu-mgr",
            "nvidia-xid-logd",
            "README.vgpu",
            "sriov-manage",
            "vgpuConfig.xml",
        ]
        self.copy_all(self.host_root, self.out_root, copy_map)

        self.patch_binary_ver_from_host_to_guest(
            self.host_root / f"libnvidia-vgpu.so.{self.host_version}",
            self.out_root / f"libnvidia-vgpu.so.{self.guest_version}",
        )
        self.patch_binary_ver_from_host_to_guest(
            self.host_root / f"libnvidia-vgxcfg.so.{self.host_version}",
            self.out_root / f"libnvidia-vgxcfg.so.{self.guest_version}",
        )
        self.patch_binary_ver_from_host_to_guest(
            self.host_root / "nvidia-vgpud",
            self.out_root / "nvidia-vgpud",
        )
        self.patch_binary_ver_from_host_to_guest(
            self.host_root / "nvidia-vgpu-mgr",
            self.out_root / "nvidia-vgpu-mgr",
        )
        logger.info(f"Finished merging files")

    def merge_sandbox_utils_filelist(self):
        host_path = self.host_root / "sandboxutils-filelist.json"
        guest_path = self.guest_root / "sandboxutils-filelist.json"
        out_path = self.out_root / "sandboxutils-filelist.json"

        host_filelist: List[Dict[str, str]] = json.loads(host_path.read_text())
        guest_filelist: List[Dict[str, str]] = json.loads(guest_path.read_text())
        guest_exist_names = set(entry["name"] for entry in guest_filelist)
        ignore_prefixes = ("libnvidia-ml.so",)
        for entry in host_filelist:
            if entry["name"].startswith(ignore_prefixes):
                logger.debug(f"Ignoring: {entry['name']}")
                continue
            if entry["name"] not in guest_exist_names:
                guest_filelist.append(entry)
        self.write_file(out_path, json.dumps(guest_filelist, indent=4))
        logger.info(f"Merged: sandboxutils-filelist.json")

    def merge_manifest(self):
        host_path = self.host_root / ".manifest"
        guest_path = self.guest_root / ".manifest"
        out_path = self.out_root / ".manifest"

        host_lines = host_path.read_text().splitlines()
        guest_lines = guest_path.read_text().splitlines()
        merged_lines: List[str] = guest_lines[0:8]

        # insert 'nvidia-vgpu-vfio' module
        modules = guest_lines[3].split()
        if "nvidia-vgpu-vfio" not in modules:
            modules.insert(1, "nvidia-vgpu-vfio")
        merged_lines[3] = " ".join(modules)

        files_host = set(host_lines[8:])
        files_guest = set(guest_lines[8:])
        files_merged = list(sorted(files_guest.union(files_host)))
        files_final: Set[str] = set()

        for file in files_merged:
            if self.host_version in file:
                file = file.replace(self.host_version, self.guest_version)
            file_path = file.split(" ")[0]
            if not Path(self.out_root / file_path).exists() and "SYMLINK" not in file:
                logger.debug(f"Ignored non-exist and not-symlink file: {file_path}")
                continue
            if file.startswith("libnvidia-ml.so.1") and self.guest_version not in file:
                logger.debug(f"Ignored mismatched version of libnvidia-ml.so.1: {file}")
                continue
            files_final.add(file)
        merged_lines.extend(sorted(files_final))

        self.write_file(out_path, "\n".join(merged_lines))
        logger.info(f"Merged: .manifest")

    def start(self):
        logger.info(f"Copying original guest driver...")
        shutil.copytree(self.guest_root, self.out_root, dirs_exist_ok=True)

        self.replace_firmware()
        self.merge_init_scripts()
        self.merge_kernel(is_open=False)
        self.merge_kernel(is_open=True)
        self.merge_files()
        self.merge_sandbox_utils_filelist()
        self.merge_manifest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--host",
        action="store",
        type=str,
        required=True,
        help="Path to extracted host driver",
    )
    parser.add_argument(
        "--guest",
        action="store",
        type=str,
        required=True,
        help="Path to extracted guest driver",
    )
    parser.add_argument(
        "-o",
        "--out",
        action="store",
        type=str,
        required=True,
        help="Path to output directory",
    )
    options = CmdOptions(**vars(parser.parse_known_args()[0]))
    NVvGPUDriverHybridizer(
        host_extracted_root=options.host,
        guest_extracted_root=options.guest,
        out_root=options.out,
    ).start()
