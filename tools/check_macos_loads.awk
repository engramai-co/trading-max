$1 == "cmd" && $2 ~ /^LC_/ {
    if (pending) exit 1
    seen = 1
    pending = $2 ~ /_DYLIB$/ && $2 != "LC_ID_DYLIB"
}
pending && $1 == "name" {
    if ($2 !~ /^(\/usr\/lib\/|\/System\/Library\/|@(loader_path|executable_path|rpath)\/)/) {
        print file, $2
        exit 1
    }
    pending = 0
}
END { if (!seen || pending) exit 1 }
