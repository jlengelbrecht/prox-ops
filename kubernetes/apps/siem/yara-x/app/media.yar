// SEC-07 v1. Apply only to declared audio/video jobs. All hits mean review.
// These structural indicators never classify a file as malicious or safe.
rule Media_Unexpected_Windows_Image {
    condition:
        filesize >= 64 and uint16(0) == 0x5a4d and uint32(60) >= 64 and
        uint32(60) <= filesize - 4 and uint32(uint32(60)) == 0x00004550
}
rule Media_Unexpected_ELF {
    condition:
        uint32be(0) == 0x7f454c46 and (uint8(4) == 1 or uint8(4) == 2)
}
rule Media_Unexpected_MachO {
    condition:
        uint32be(0) == 0xfeedface or uint32be(0) == 0xfeedfacf or
        uint32(0) == 0xfeedface or uint32(0) == 0xfeedfacf
}
rule Media_Unexpected_Shell_Link {
    strings:
        $header = { 4C 00 00 00 01 14 02 00 00 00 00 00 C0 00 00 00 00 00 00 46 }
    condition:
        $header at 0
}
rule Media_Unexpected_Script_Header {
    condition:
        uint16be(0) == 0x2321
}
rule Media_Unexpected_Archive {
    strings:
        $rar = { 52 61 72 21 1A 07 }
        $seven = { 37 7A BC AF 27 1C }
    condition:
        $rar at 0 or $seven at 0 or uint32be(0) == 0x504b0304 or
        uint32be(0) == 0x504b0506 or uint32be(0) == 0x504b0708 or
        (uint16be(0) == 0x1f8b and uint8(2) == 8)
}
rule Media_Unexpected_Document {
    strings:
        $ole = { D0 CF 11 E0 A1 B1 1A E1 }
        $pdf = "%PDF-"
    condition:
        $ole at 0 or $pdf at 0
}
rule Media_Unexpected_Disc {
    strings:
        $iso = "CD001"
        $udf = "BEA01"
    condition:
        $iso at 32769 or $udf at 32769
}
rule Media_Unexpected_Zip_Trailer {
    strings:
        $local = { 50 4B 03 04 }
        $central = { 50 4B 01 02 }
        $end = { 50 4B 05 06 }
    condition:
        filesize >= 22 and uint32be(0) != 0x504b0304 and
        $local and $central and (
            (filesize <= 65557 and $end in (0 .. filesize-22)) or
            (filesize > 65557 and $end in (filesize-65557 .. filesize-22))
        )
}
