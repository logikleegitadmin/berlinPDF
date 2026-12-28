"""Protect the part's own outline from image-space erasing.

Erase boxes and lines (titles, callouts, leader lines, artwork) are chosen by eye and often
touch the part. Painting them white cut walls, corners and nozzles out of the part (Review 1.0:
16oz gasket, 16oz SS cylinder, AD10817A, TR343 sprayer). part_edge(gray) returns the ink pixels
of the part's silhouette; every white-out skips those pixels, so a leader touching the part is
removed except for the few pixels where it meets the outline.
"""
import cv2
import numpy as np


def part_edge(gray, band=4):
    H, W = gray.shape
    ink = (gray < 170).astype(np.uint8) * 255
    k = max(7, int(max(H, W) / 100)) | 1
    closed = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    pad = cv2.copyMakeBorder(closed, 2, 2, 2, 2, cv2.BORDER_CONSTANT, 0)
    cv2.floodFill(pad, np.zeros((pad.shape[0] + 2, pad.shape[1] + 2), np.uint8), (0, 0), 255)
    filled = cv2.bitwise_not(pad)[2:-2, 2:-2] | closed
    o = max(9, int(min(H, W) * 0.03)) | 1                   # drop thin dimension/extension lines
    body = cv2.morphologyEx(filled, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (o, o)))
    n, lab, st, _ = cv2.connectedComponentsWithStats(body)
    if n < 2: return np.zeros_like(gray, bool)
    j = 1 + int(np.argmax(st[1:, 4]))
    if st[j, 4] < 0.03 * H * W: return np.zeros_like(gray, bool)   # no clear part found: protect nothing
    part = (lab == j).astype(np.uint8)
    edge = cv2.morphologyEx(part, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
    edge = cv2.dilate(edge, np.ones((2 * band + 1, 2 * band + 1), np.uint8)) > 0
    return edge & (gray < 200)
