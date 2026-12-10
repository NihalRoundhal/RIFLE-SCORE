"""
Multi-Target Detection and Scoring for 10m Air Rifle Competition Sheets.

Supports:
- 10-Bull & 12-Bull Competition Sheets (e.g. Krüger, Edelmann 10m Air Rifle cards).
- 5-Bull Training Sheets & Multi-Card Photography.
- Accurate detection and physical pellet radius marking (2.25 mm radius / 4.5 mm caliber).
- Sub-pixel center distance calculations and touch-point ring scoring.
"""

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
import cv2
import numpy as np

from app.scorer import (
    BLACK_AIMING_MARK_DIAMETER_MM,
    BLACK_AIMING_MARK_RADIUS_MM,
    PELLET_DIAMETER_MM,
    PELLET_RADIUS_MM,
    RING_DIAMETERS_MM,
    calculate_score,
)


@dataclass
class DetectedShot:
    shot_index: int
    target_id: int
    score: int              # Integer score (0 - 10)
    decimal_score: float    # ISSF Decimal score (e.g. 10.4)
    ring: str               # "X", "10", "9", ..., "1", "M"
    distance_mm: float      # Distance from bullseye center in mm
    bull_x: float           # Coordinate in cropped bullseye space (px)
    bull_y: float
    full_x: float           # Coordinate in full photo space (px)
    full_y: float
    radius_px: float = 0.0  # Calibrated radius in pixels
    radius_mm: float = 2.25 # Physical pellet radius (2.25 mm for 4.5mm caliber)


@dataclass
class TargetBull:
    target_id: int          # 1, 2, ..., N (ordered top-to-bottom, left-to-right)
    center_x: float         # Center in full image (px)
    center_y: float
    radius_px: float        # Radius of 30.5mm black aiming mark in pixels
    pixels_per_mm: float    # Derived scale factor for this bull
    bbox: Tuple[int, int, int, int]  # (x, y, w, h) crop bounding box in full image
    shots: List[DetectedShot] = field(default_factory=list)


class MultiTargetDetector:
    def __init__(self) -> None:
        pass

    def detect_bulls(self, image: np.ndarray, single_bull: bool = True) -> List[TargetBull]:
        """
        Detect the 30.5 mm black aiming mark(s) on the target card.
        When single_bull=True (default), returns only the single best circular
        black bullseye in the photo so background objects or shots are never
        mistaken for a second bull.
        """
        h, w = image.shape[:2]
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

        blur_k = max(5, int(round(min(h, w) * 0.003)) | 1)
        blurred = cv2.GaussianBlur(gray, (blur_k, blur_k), 0)

        _, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

        close_k = max(5, int(round(min(h, w) * 0.006)) | 1)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_k, close_k))
        closed = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel, iterations=2)

        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        candidate_bulls = []
        frame_area = w * h
        diag = math.hypot(w / 2.0, h / 2.0)

        for cnt in contours:
            if len(cnt) < 5:
                continue

            area = cv2.contourArea(cnt)
            if area < (0.0008 * frame_area) or area > (0.35 * frame_area):
                continue

            perimeter = cv2.arcLength(cnt, True)
            if perimeter <= 0:
                continue

            circularity = (4 * math.pi * area) / (perimeter**2)
            if circularity < 0.55:
                continue

            ellipse = cv2.fitEllipse(cnt)
            (ex, ey), (ma, mi), angle = ellipse
            if mi <= 0 or (ma / mi) > 1.8:
                continue

            radius_px = (ma + mi) / 4.0
            ppm = radius_px / BLACK_AIMING_MARK_RADIUS_MM

            center_dist = math.hypot(ex - w / 2.0, ey - h / 2.0) / max(1.0, diag)
            quality = circularity * (1.0 - 0.35 * center_dist) * math.sqrt(area / frame_area)
            candidate_bulls.append((ex, ey, radius_px, ppm, ellipse, quality))

        if not candidate_bulls:
            cx, cy = w / 2.0, h / 2.0
            r_px = min(w, h) * 0.18
            ppm = r_px / BLACK_AIMING_MARK_RADIUS_MM
            candidate_bulls.append((cx, cy, r_px, ppm, None, 1.0))

        if single_bull:
            best = max(candidate_bulls, key=lambda b: b[5])
            deduped = [best]
        else:
            radii = [b[2] for b in candidate_bulls]
            max_r = max(radii)
            filtered_bulls = [
                b for b in candidate_bulls
                if b[2] >= (max_r * 0.65)
            ]

            if not filtered_bulls:
                filtered_bulls = candidate_bulls

            deduped = []
            for b in filtered_bulls:
                bx, by, br, bppm, bellipse, _q = b
                duplicate = False
                for db in deduped:
                    if math.hypot(bx - db[0], by - db[1]) < (max_r * 0.8):
                        duplicate = True
                        break
                if not duplicate:
                    deduped.append(b)

        sorted_raw = self._sort_bulls_grid(deduped)

        target_bulls: List[TargetBull] = []
        for idx, (bx, by, br, bppm, _, _q) in enumerate(sorted_raw, start=1):
            crop_half_px = int(round(br * (38.0 / BLACK_AIMING_MARK_RADIUS_MM)))
            x1 = max(0, int(round(bx - crop_half_px)))
            y1 = max(0, int(round(by - crop_half_px)))
            x2 = min(w, int(round(bx + crop_half_px)))
            y2 = min(h, int(round(by + crop_half_px)))

            target_bulls.append(
                TargetBull(
                    target_id=idx,
                    center_x=float(bx),
                    center_y=float(by),
                    radius_px=float(br),
                    pixels_per_mm=float(bppm),
                    bbox=(x1, y1, x2 - x1, y2 - y1),
                    shots=[],
                )
            )

        return target_bulls

    def detect_shots_in_bull(
        self,
        image: np.ndarray,
        bull: TargetBull,
        reference_image: Optional[np.ndarray] = None,
        max_shots: int = 1,
    ) -> List[DetectedShot]:
        """
        Detect bullet hole(s) inside or surrounding a specific target bull.
        Limits detection to max_shots per target (configurable 1 to 5).
        """
        x, y, bw, bh = bull.bbox
        crop = image[y : y + bh, x : x + bw]
        if crop.size == 0:
            return []

        rel_cx = bull.center_x - x
        rel_cy = bull.center_y - y
        ppm = bull.pixels_per_mm
        expected_r_px = PELLET_RADIUS_MM * ppm
        expected_area_px = math.pi * (expected_r_px**2)

        crop_gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        shots: List[DetectedShot] = []

        if reference_image is not None and reference_image.shape == image.shape:
            ref_crop = reference_image[y : y + bh, x : x + bw]
            ref_gray = cv2.cvtColor(ref_crop, cv2.COLOR_BGR2GRAY)

            crop_mean = float(np.mean(crop_gray))
            ref_mean = float(np.mean(ref_gray))
            adjusted_ref = np.clip(ref_gray.astype(np.float32) + (crop_mean - ref_mean), 0, 255).astype(np.uint8)

            diff = cv2.absdiff(crop_gray, adjusted_ref)
            blurred = cv2.GaussianBlur(diff, (5, 5), 0)
            _, thresh = cv2.threshold(blurred, 35, 255, cv2.THRESH_BINARY)
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
            thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)
            contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

            shot_idx = 1
            for cnt in contours:
                area = cv2.contourArea(cnt)
                if area < (expected_area_px * 0.25) or area > (expected_area_px * 4.0):
                    continue

                perimeter = cv2.arcLength(cnt, True)
                if perimeter == 0:
                    continue
                circ = (4 * math.pi * area) / (perimeter**2)
                if circ < 0.35:
                    continue

                M = cv2.moments(cnt)
                if M["m00"] == 0:
                    continue
                hx = M["m10"] / M["m00"]
                hy = M["m01"] / M["m00"]

                int_s, dec_s, ring, dist_mm = calculate_score(hx, hy, rel_cx, rel_cy, ppm)
                shots.append(
                    DetectedShot(
                        shot_index=shot_idx,
                        target_id=bull.target_id,
                        score=int_s,
                        decimal_score=dec_s,
                        ring=ring,
                        distance_mm=dist_mm,
                        bull_x=round(hx, 1),
                        bull_y=round(hy, 1),
                        full_x=round(x + hx, 1),
                        full_y=round(y + hy, 1),
                        radius_px=round(expected_r_px, 1),
                        radius_mm=PELLET_RADIUS_MM,
                    )
                )
                shot_idx += 1

            if shots:
                # Keep top max_shots closest to center
                shots.sort(key=lambda s: s.distance_mm)
                shots = shots[:max_shots]
                # Re-index
                for i, s in enumerate(shots, 1):
                    s.shot_index = i
                bull.shots = shots
                return shots

        # Single-image detection
        shots = self._detect_holes_single_image(crop_gray, rel_cx, rel_cy, bull, expected_r_px, x, y, crop_bgr=crop)
        if shots:
            shots.sort(key=lambda s: s.distance_mm)
            shots = shots[:max_shots]
            for i, s in enumerate(shots, 1):
                s.shot_index = i
        bull.shots = shots
        return shots

    def _detect_holes_single_image(
        self,
        crop_gray: np.ndarray,
        rel_cx: float,
        rel_cy: float,
        bull: TargetBull,
        expected_r_px: float,
        crop_x: int,
        crop_y: int,
        crop_bgr: Optional[np.ndarray] = None,
    ) -> List[DetectedShot]:
        """
        Detect 4.5mm pellet punctures on a single photo using Radial-Symmetry
        Self-Reference + Color Anomaly + Circular Template Correlation.

        Because a clean 10m Air Rifle target is radially symmetric around (rel_cx, rel_cy)
        and achromatic (black/white), subtracting the radial median profile isolates:
          - Dark holes in the white rings (1-3)
          - Notches/holes straddling the Ring 4 (30.5mm) black/white border
          - Bright/colored/deep-shadow holes + torn paper rims inside the black mark
        while keeping intact concentric rings and digits near zero.
        """
        ppm = bull.pixels_per_mm
        h, w = crop_gray.shape

        # 1. Build radial distance map from bull center
        yy, xx = np.indices((h, w), dtype=np.float32)
        dist_map = np.hypot(xx - rel_cx, yy - rel_cy)
        max_score_px = 26.0 * ppm  # Active scoring zone + small margin

        # 2. Compute radial median profile (1-pixel radial bins)
        max_r_bin = int(math.ceil(dist_map.max())) + 1
        dist_int = np.clip(np.round(dist_map).astype(np.int32), 0, max_r_bin - 1)
        radial_med = np.zeros(max_r_bin, dtype=np.float32)
        gray_f = crop_gray.astype(np.float32)

        for r_bin in range(max_r_bin):
            vals = gray_f[dist_int == r_bin]
            if vals.size > 0:
                radial_med[r_bin] = float(np.median(vals))

        # Smooth radial profile slightly (preserve sharp Ring 4 step at 15.25mm!)
        expected_bg = radial_med[dist_int]

        # 3. Radial-subtracted residual (removes printed black circle & white rings)
        residual = gray_f - expected_bg
        residual[dist_map > max_score_px] = 0.0

        # Color saturation signal (catches skin/fabric/wood behind hole)
        sat_norm = np.zeros((h, w), dtype=np.float32)
        if crop_bgr is not None and crop_bgr.size > 0:
            hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
            sat = hsv[:, :, 1].astype(np.float32)
            med_sat = float(np.median(sat[dist_map <= max_score_px])) if np.any(dist_map <= max_score_px) else 0.0
            sat_norm = np.clip(sat - med_sat - 12.0, 0.0, 255.0)

        # 4. Local Disc vs Surrounding Annulus (eliminates broad glare gradients!)
        r_in = max(3, int(round(expected_r_px * 0.85)))
        r_a1 = int(round(expected_r_px * 1.30))
        r_a2 = int(round(expected_r_px * 2.15))

        k_in_sz = r_in * 2 + 1
        ky, kx = np.indices((k_in_sz, k_in_sz), dtype=np.float32)
        in_kernel = (np.hypot(kx - r_in, ky - r_in) <= r_in).astype(np.float32)
        in_kernel /= float(np.sum(in_kernel))

        k_a_sz = r_a2 * 2 + 1
        ay, ax = np.indices((k_a_sz, k_a_sz), dtype=np.float32)
        ad = np.hypot(ax - r_a2, ay - r_a2)
        ann_kernel = ((ad >= r_a1) & (ad <= r_a2)).astype(np.float32)
        ann_kernel /= float(np.sum(ann_kernel))

        # Rim ring kernel (0.85*r .. 1.25*r) to catch torn white paper edges around black holes
        rim_kernel = ((ad >= expected_r_px * 0.80) & (ad <= expected_r_px * 1.25)).astype(np.float32)
        rim_kernel /= float(np.sum(rim_kernel))

        disc_res = cv2.filter2D(residual, cv2.CV_32F, in_kernel)
        ann_res = cv2.filter2D(residual, cv2.CV_32F, ann_kernel)
        local_contrast = np.abs(disc_res - ann_res)

        disc_sat = cv2.filter2D(sat_norm, cv2.CV_32F, in_kernel)
        ann_sat = cv2.filter2D(sat_norm, cv2.CV_32F, ann_kernel)
        local_sat = np.clip(disc_sat - ann_sat, 0.0, 255.0)

        disc_gray = cv2.filter2D(gray_f, cv2.CV_32F, in_kernel)
        ann_gray = cv2.filter2D(gray_f, cv2.CV_32F, ann_kernel)

        # Torn-rim boost ONLY for genuine deep-void dark holes (core < 34 and noticeably darker than ink)
        pos_res = np.clip(residual - 12.0, 0.0, 255.0)
        rim_bright = cv2.filter2D(pos_res, cv2.CV_32F, rim_kernel)
        is_deep_void = ((disc_res - ann_res) < -12.0) & (disc_gray < 34.0)
        dark_hole_boost = np.where(is_deep_void, rim_bright * 2.0 + 18.0, 0.0)

        # Combined hole score map
        hole_map = np.maximum(local_contrast + dark_hole_boost, local_sat * 1.6)
        hole_map[dist_map > max_score_px] = 0.0

        # 5. Non-Maximum Suppression (min spacing = 1.25 * r_px so close/grouped shots are kept)
        nms_r = max(4, int(round(expected_r_px * 1.25)))
        nms_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (nms_r * 2 + 1, nms_r * 2 + 1))
        local_max = cv2.dilate(hole_map, nms_k)
        is_peak = (hole_map == local_max) & (hole_map > 24.0) & (dist_map <= max_score_px)

        peak_ys, peak_xs = np.where(is_peak)
        candidates: List[Tuple[float, float, float]] = []

        for py, px in zip(peak_ys, peak_xs):
            score_val = float(hole_map[py, px])
            d_px = float(dist_map[py, px])
            in_g = float(disc_gray[py, px])
            out_g = float(ann_gray[py, px])
            l_sat = float(local_sat[py, px])

            # Reject center 10-dot (0.5mm white dot)
            if d_px < (0.9 * ppm) and score_val < 48.0 and l_sat < 20.0:
                continue

            # In white zone (> 15.25mm + 0.4*r): hole must be noticeably darker than surrounding paper
            if d_px > (BLACK_AIMING_MARK_RADIUS_MM * ppm + expected_r_px * 0.4):
                if (out_g - in_g) < 28.0 and l_sat < 20.0:
                    continue
            else:
                # Inside or on border of black aiming mark:
                if score_val < 34.0:
                    continue

            candidates.append((float(px), float(py), score_val))

        # Sort strongest candidates first, enforce minimum separation
        candidates.sort(key=lambda c: c[2], reverse=True)
        detected_centers: List[Tuple[float, float, float]] = []
        min_sep = expected_r_px * 1.15
        for hx, hy, _ in candidates:
            if not any(math.hypot(hx - dx, hy - dy) < min_sep for dx, dy, _ in detected_centers):
                detected_centers.append((hx, hy, expected_r_px))

        shots: List[DetectedShot] = []
        for idx, (hx, hy, hr) in enumerate(detected_centers, start=1):
            int_s, dec_s, ring, dist_mm = calculate_score(hx, hy, rel_cx, rel_cy, ppm)
            shots.append(
                DetectedShot(
                    shot_index=idx,
                    target_id=bull.target_id,
                    score=int_s,
                    decimal_score=dec_s,
                    ring=ring,
                    distance_mm=dist_mm,
                    bull_x=round(hx, 1),
                    bull_y=round(hy, 1),
                    full_x=round(crop_x + hx, 1),
                    full_y=round(crop_y + hy, 1),
                    radius_px=round(hr, 1),
                    radius_mm=PELLET_RADIUS_MM,
                )
            )

        return shots

    @staticmethod
    def _sort_bulls_grid(bulls: List[Tuple]) -> List[Tuple]:
        if not bulls:
            return []
        sorted_by_y = sorted(bulls, key=lambda b: b[1])
        median_r = np.median([b[2] for b in bulls])
        row_height_thresh = median_r * 1.5

        rows: List[List[Tuple]] = []
        current_row: List[Tuple] = [sorted_by_y[0]]

        for b in sorted_by_y[1:]:
            row_y = np.mean([item[1] for item in current_row])
            if abs(b[1] - row_y) < row_height_thresh:
                current_row.append(b)
            else:
                rows.append(sorted(current_row, key=lambda item: item[0]))
                current_row = [b]

        if current_row:
            rows.append(sorted(current_row, key=lambda item: item[0]))

        ordered = []
        for row in rows:
            ordered.extend(row)
        return ordered
