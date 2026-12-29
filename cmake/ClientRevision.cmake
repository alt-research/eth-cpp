# Run in the project root at build time. A standalone archive can be nested
# inside a different checkout, so only consult Git when this root owns HEAD.
if(EXISTS ".git")
    execute_process(COMMAND git rev-parse --verify HEAD OUTPUT_VARIABLE revision
                    ERROR_QUIET OUTPUT_STRIP_TRAILING_WHITESPACE)
    if(revision MATCHES "^[0-9a-f]+$")
        string(SUBSTRING "${revision}" 0 8 commit)
    else()
        set(commit "00000000")
    endif()
else()
    set(commit "${ARCHIVE_REVISION}")
endif()
string(LENGTH "${commit}" length)
if(NOT length EQUAL 8 OR NOT commit MATCHES "^[0-9a-f]+$")
    message(FATAL_ERROR "Expected eight lowercase hex digits for the client revision")
endif()

# Leave the timestamp alone on a no-op build. Only this tiny object and
# the link step depend on the commit reported by engine_getClientVersionV1.
file(CONFIGURE OUTPUT "${OUTPUT}" CONTENT
    "namespace eth { extern const char client_commit[] = \"0x@commit@\"; }\n" @ONLY)
