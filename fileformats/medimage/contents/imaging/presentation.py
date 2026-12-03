import typing as ty

from fileformats.core.exceptions import FormatMismatchError

from .. import ContentsClassifier

if ty.TYPE_CHECKING:
    from fileformats.core import FileSet

# All the softcopy presentation state storage SOP classes (grayscale, color,
# pseudo-color, blending, XA/XRF, planar MPR, volume rendering, etc...) are numbered
# under this root
PRESENTATION_STATE_SOP_CLASS_ROOT = "1.2.840.10008.5.1.4.1.1.11."


def _instances(fileset: "FileSet") -> ty.List["FileSet"]:
    """The individual DICOM files of a file-set to check, which is either a single
    DICOM file or a collection of them (e.g. a DicomSeries or DicomDir).

    All instances of a series share the same SOP class, so only the first instance of
    a DicomSeries is returned, to keep validation cheap for large series. A DicomDir
    can mix presentation states with other objects, so all its instances are
    returned."""
    from fileformats.core.collection import TypedCollection

    from fileformats.medimage.dicom import DicomSeries

    if isinstance(fileset, DicomSeries):
        return list(fileset.contents[:1])
    if isinstance(fileset, TypedCollection):
        return list(fileset.contents)
    return [fileset]


class PresentationState(ContentsClassifier):
    """DICOM softcopy presentation states (modality "PR"), which don't contain any
    image data themselves, but specify how other images should be presented, e.g. the
    window, zoom, rotation, and any graphic annotations to overlay on them"""

    description = "DICOM softcopy presentation state"

    # Keys read from each DICOM file to validate the classifier
    VALIDATION_KEYS: ty.Tuple[str, ...] = ("SOPClassUID",)

    @classmethod
    def validate(cls, fileset: "FileSet") -> None:
        instances = _instances(fileset)
        if not instances:
            raise FormatMismatchError(f"{fileset} doesn't contain any DICOM files")
        for instance in instances:
            metadata = instance.read_metadata(metadata_keys=list(cls.VALIDATION_KEYS))
            cls.validate_instance(instance, metadata)

    @classmethod
    def validate_instance(
        cls, instance: "FileSet", metadata: ty.Mapping[str, ty.Any]
    ) -> None:
        """Checks the metadata of a single DICOM file of the file-set

        Parameters
        ----------
        instance : FileSet
            the DICOM file being checked
        metadata : Mapping[str, Any]
            the metadata read from the file (the `VALIDATION_KEYS` tags)

        Raises
        ------
        FormatMismatchError
            if the DICOM file isn't a presentation state
        """
        sop_class_uid = str(metadata.get("SOPClassUID", ""))
        if not sop_class_uid.startswith(PRESENTATION_STATE_SOP_CLASS_ROOT):
            raise FormatMismatchError(
                f"{instance} isn't a DICOM presentation state (its SOP class is "
                f"{sop_class_uid!r})"
            )


class GraphicAnnotation(PresentationState):
    """DICOM presentation states that contain graphic annotations, i.e. text and vector
    graphics (polylines, circles, ellipses, etc...) to overlay on an image. Some
    vendors use them on their own to store reports (e.g. the tables, colour bars and
    histograms of the Siemens syngo liver evaluation), in which case the image they
    reference is just a blank canvas."""

    description = "DICOM presentation state with graphic annotations"

    VALIDATION_KEYS = PresentationState.VALIDATION_KEYS + ("GraphicAnnotationSequence",)

    @classmethod
    def validate_instance(
        cls, instance: "FileSet", metadata: ty.Mapping[str, ty.Any]
    ) -> None:
        super().validate_instance(instance, metadata)
        if not metadata.get("GraphicAnnotationSequence"):
            raise FormatMismatchError(
                f"{instance} is a DICOM presentation state, but doesn't contain any "
                "graphic annotations"
            )
