import shutil

import pydicom
import pytest

from fileformats.core.exceptions import FormatMismatchError
from fileformats.medimage import (
    DicomDir,
    DicomImage,
    DicomSeries,
    GraphicAnnotation,
    PresentationState,
)


def test_graphic_annotation_series(tmp_path):
    series = DicomSeries[GraphicAnnotation].sample(tmp_path)
    assert len(series.contents) == 2
    assert DicomSeries[GraphicAnnotation].matches(series.fspaths)
    assert DicomSeries[PresentationState].matches(series.fspaths)


def test_graphic_annotation_single_file(tmp_path):
    series = DicomSeries[GraphicAnnotation].sample(tmp_path)
    for fspath in series.fspaths:
        assert DicomImage[GraphicAnnotation].matches(fspath)


def test_image_series_not_presentation_state(tmp_path):
    series = DicomSeries.sample(tmp_path)
    assert not DicomSeries[PresentationState].matches(series.fspaths)
    with pytest.raises(FormatMismatchError, match="isn't a DICOM presentation state"):
        DicomSeries[GraphicAnnotation](series.fspaths)


def test_presentation_state_without_graphics(tmp_path):
    series = DicomSeries[GraphicAnnotation].sample(tmp_path)
    for fspath in series.fspaths:
        ds = pydicom.dcmread(fspath)
        del ds.GraphicAnnotationSequence
        ds.save_as(fspath)
    assert DicomSeries[PresentationState].matches(series.fspaths)
    with pytest.raises(FormatMismatchError, match="doesn't contain any graphic"):
        DicomSeries[GraphicAnnotation](series.fspaths)


def test_series_only_first_instance_checked(tmp_path):
    """All the instances of a series share the same SOP class, so only its first
    instance is checked"""
    series = DicomSeries[GraphicAnnotation].sample(tmp_path)
    first, second = series.contents
    ds = pydicom.dcmread(second.fspath)
    del ds.GraphicAnnotationSequence
    ds.save_as(second.fspath)
    assert DicomSeries[GraphicAnnotation].matches(series.fspaths)
    ds = pydicom.dcmread(first.fspath)
    del ds.GraphicAnnotationSequence
    ds.save_as(first.fspath)
    assert not DicomSeries[GraphicAnnotation].matches(series.fspaths)


def test_mixed_dir_not_graphic_annotation(tmp_path):
    """A directory can mix presentation states with other objects, so all its files
    need to contain graphic annotations"""
    series = DicomSeries[GraphicAnnotation].sample(tmp_path / "sample")
    dicom_dir = tmp_path / "dicom-dir"
    dicom_dir.mkdir()
    for instance in series.contents:
        shutil.copy(instance.fspath, dicom_dir / instance.fspath.name)
    assert DicomDir[GraphicAnnotation].matches(dicom_dir)
    # Strip the annotations from the last instance only
    last = DicomDir(dicom_dir).contents[-1]
    ds = pydicom.dcmread(last.fspath)
    del ds.GraphicAnnotationSequence
    ds.save_as(last.fspath)
    assert not DicomDir[GraphicAnnotation].matches(dicom_dir)
