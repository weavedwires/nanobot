from __future__ import annotations

from nanobot.computer.addresses import LocalAddress, parse_ip_addresses

_SAMPLE = """\
1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
1: lo    inet6 ::1/128 scope host noprefixroute \\       valid_lft forever preferred_lft forever
2: enp7s0    inet 192.168.1.100/24 metric 100 brd 192.168.1.255 scope global enp7s0\\       valid_lft forever preferred_lft forever
2: enp7s0    inet6 fd27:5429:a8c8::bcb/128 scope global dynamic noprefixroute \\       valid_lft 42265sec
2: enp7s0    inet6 fe80::224:54ff:feb9:35dc/64 scope link proto kernel_ll \\       valid_lft forever
4: virbr0    inet 192.168.122.1/24 brd 192.168.122.255 scope global virbr0\\       valid_lft forever
6: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\       valid_lft forever
7: br-ac444825b79f    inet 172.18.0.1/16 brd 172.18.255.255 scope global br-ac444825b79f\\       valid_lft forever
8: veth56a6dc9@if5    inet 172.19.0.2/16 scope global veth56a6dc9\\       valid_lft forever
10: tun0    inet6 200:200:200:74:7972:7b8e:6a12:34e1/7 scope global \\       valid_lft forever
"""


def test_parse_ip_addresses_skips_loopback_containers_and_link_local() -> None:
    addresses = parse_ip_addresses(_SAMPLE)

    assert [address.address for address in addresses] == [
        "192.168.1.100",
        "fd27:5429:a8c8::bcb",
        "200:200:200:74:7972:7b8e:6a12:34e1",
    ]
    assert {address.interface for address in addresses} == {"enp7s0", "tun0"}


def test_parse_ip_addresses_dedupes_and_ignores_garbage() -> None:
    text = (
        "2: eth0    inet 10.0.0.5/24 scope global eth0\n"
        "3: eth1    inet 10.0.0.5/24 scope global eth1\n"
        "not an ip line\n"
    )

    assert [a.address for a in parse_ip_addresses(text)] == ["10.0.0.5"]


def test_with_port_brackets_ipv6() -> None:
    assert LocalAddress("eth0", "10.0.0.5").with_port(8380) == "10.0.0.5:8380"
    assert LocalAddress("tun0", "200::1").with_port(8380) == "[200::1]:8380"
