-- Some uploaders (e.g. ZIP exports) send image instances as header-only files without Pixel Data.
-- Orthanc never overwrites a stored instance, so accepting one of those would make the complete
-- copy be discarded as a duplicate when it arrives. Images are recognised by having Rows.
function ReceivedInstanceFilter(dicom, origin, info)
  if info ~= nil and info["HasPixelData"] == false and dicom["Rows"] ~= nil then
    print("Rejected image without pixel data: " .. tostring(dicom["SOPInstanceUID"]))
    return false
  end
  return true
end
