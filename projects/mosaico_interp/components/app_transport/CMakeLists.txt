idf_component_register(
    SRCS "app_transport.c"
    INCLUDE_DIRS "include"
    REQUIRES app_network esp_timer lwip
)
